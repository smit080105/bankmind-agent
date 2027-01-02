"""FastAPI surface for the Supervisor agent, HITL escalation management,
cryptographic audit verification, and double-entry accounting.

API routes live under /api/* so the dashboard can be mounted at the root
path without any route-collision ambiguity.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Optional

import jwt
from pydantic import ValidationError
from fastapi import FastAPI, HTTPException, Header, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from jwt import PyJWKClientConnectionError, PyJWKClientError

from app.config import (
    AUTH_MODE,
    BANKMIND_API_KEY,
    CORS_ALLOWED_ORIGINS,
    ENTRA_API_AUDIENCE,
    ENTRA_API_SCOPE,
    ENTRA_REDIRECT_URI,
    ENTRA_SPA_CLIENT_ID,
    ENTRA_TENANT_ID,
    TRUSTED_HOSTS,
)
from app.database import (
    init_schema,
    revert_expired_limits,
    get_conn,
    get_customer,
    get_escalations,
    get_escalation_by_id,
    resolve_escalation,
    resolve_escalation_atomically,
    get_action_ledger,
    get_general_ledger_entries,
    get_idempotency_record,
    save_idempotency_record,
    start_idempotency_request,
    complete_idempotency_request,
    fail_idempotency_request,
)
from app.models import (
    ConversationReply,
    Decision,
    DecisionRequest,
    EscalationReviewRequest,
    AuditVerificationResponse,
)
from app import conversations
from app.agents import supervisor, execution_agent
from app.security import audit
from app.security.entra import validate_entra_access_token
from app.security.request_size import RequestBodyLimitMiddleware

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("bankmind")

IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{7,127}$")


async def _revert_expired_limits_hourly():
    """Ends temporary increases on time even if nobody uses the account."""
    while True:
        try:
            await run_in_threadpool(revert_expired_limits)
        except Exception:
            logger.exception("Could not revert expired temporary limits")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if "*" in CORS_ALLOWED_ORIGINS:
        raise RuntimeError(
            "CORS_ALLOWED_ORIGINS must list explicit origins; '*' is not allowed."
        )
    if "*" in TRUSTED_HOSTS:
        raise RuntimeError("TRUSTED_HOSTS must list explicit hosts; '*' is not allowed.")
    if AUTH_MODE == "api_key":
        if not BANKMIND_API_KEY:
            raise RuntimeError(
                "BANKMIND_API_KEY must be configured when AUTH_MODE=api_key."
            )
        if len(BANKMIND_API_KEY) < 32:
            raise RuntimeError("BANKMIND_API_KEY must contain at least 32 characters.")
    elif AUTH_MODE == "entra":
        missing = [
            name for name, value in (
                ("ENTRA_TENANT_ID", ENTRA_TENANT_ID),
                ("ENTRA_API_AUDIENCE", ENTRA_API_AUDIENCE),
                ("ENTRA_SPA_CLIENT_ID", ENTRA_SPA_CLIENT_ID),
                ("ENTRA_API_SCOPE", ENTRA_API_SCOPE),
            ) if not value
        ]
        if missing:
            raise RuntimeError(
                "Missing Entra configuration: " + ", ".join(missing)
            )
        try:
            uuid.UUID(ENTRA_TENANT_ID)
        except ValueError as exc:
            raise RuntimeError("ENTRA_TENANT_ID must be a tenant GUID.") from exc
    else:
        raise RuntimeError("AUTH_MODE must be either 'api_key' or 'entra'.")
    init_schema()
    revert_task = asyncio.create_task(_revert_expired_limits_hourly())
    try:
        yield
    finally:
        revert_task.cancel()


app = FastAPI(
    title="bankmind-agent",
    description="Agentic AI banking supervisor — Enterprise Phase 3 with HITL and Cryptographic Audit",
    version="0.3.0",
    lifespan=lifespan,
    docs_url="/docs" if AUTH_MODE == "api_key" else None,
    redoc_url="/redoc" if AUTH_MODE == "api_key" else None,
    openapi_url="/openapi.json" if AUTH_MODE == "api_key" else None,
)

app.add_middleware(RequestBodyLimitMiddleware, max_body_size=64 * 1024)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=TRUSTED_HOSTS)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)


@app.middleware("http")
async def protect_api_and_set_security_headers(request, call_next):
    correlation_id = request.headers.get("X-Correlation-ID", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", correlation_id):
        correlation_id = uuid.uuid4().hex
    request.state.correlation_id = correlation_id
    response = None
    public_api_paths = {"/api/health", "/api/ready", "/api/auth/config"}
    if (
        request.url.path.startswith("/api/")
        and request.url.path not in public_api_paths
        and request.method != "OPTIONS"
    ):
        if AUTH_MODE == "api_key":
            if not BANKMIND_API_KEY:
                response = JSONResponse(
                    status_code=503,
                    content={"detail": "API authentication is not configured."},
                )
            else:
                supplied_key = request.headers.get("authorization", "")
                expected_key = f"Bearer {BANKMIND_API_KEY}"
                if not hmac.compare_digest(
                    supplied_key.encode("utf-8"), expected_key.encode("utf-8")
                ):
                    response = JSONResponse(
                        status_code=401,
                        content={"detail": "A valid API key is required."},
                        headers={"WWW-Authenticate": "Bearer"},
                    )
        elif AUTH_MODE == "entra":
            supplied = request.headers.get("authorization", "")
            scheme, _, token = supplied.partition(" ")
            if scheme.lower() != "bearer" or not token:
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "A valid Entra access token is required."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            else:
                try:
                    claims = await run_in_threadpool(
                        validate_entra_access_token, token
                    )
                except PyJWKClientConnectionError:
                    logger.exception("Could not retrieve Entra signing keys")
                    response = JSONResponse(
                        status_code=503,
                        content={"detail": "Authentication service is temporarily unavailable."},
                    )
                except (jwt.PyJWTError, PyJWKClientError):
                    response = JSONResponse(
                        status_code=401,
                        content={"detail": "The Entra access token is invalid."},
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                else:
                    required_roles = _required_entra_roles(
                        request.url.path, request.method
                    )
                    role_claim = claims.get("roles")
                    token_roles = (
                        set(role_claim)
                        if isinstance(role_claim, list)
                        and all(isinstance(role, str) for role in role_claim)
                        else set()
                    )
                    if not token_roles.intersection(required_roles):
                        response = JSONResponse(
                            status_code=403,
                            content={"detail": "This account is not authorized for this operation."},
                        )
        else:
            response = JSONResponse(
                status_code=503,
                content={"detail": "API authentication is not configured."},
            )

    if response is None:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if not request.url.path.startswith(("/docs", "/redoc")):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; connect-src 'self' https://login.microsoftonline.com; "
            "frame-src https://login.microsoftonline.com; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
        )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    forwarded_proto = request.headers.get("x-forwarded-proto", "").lower()
    if request.url.scheme == "https" or forwarded_proto == "https":
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["X-Correlation-ID"] = correlation_id
    logger.info(
        "request_complete method=%s path=%s status=%s correlation_id=%s",
        request.method,
        request.url.path,
        response.status_code,
        correlation_id,
    )
    return response


def _required_entra_roles(path: str, method: str) -> set[str]:
    if method == "POST" and path == "/api/decide":
        return {"BankMind.Operator"}
    if method == "POST" and re.fullmatch(r"/api/conversations/[^/]+/(reply|accept)", path):
        return {"BankMind.Operator"}
    if method == "POST" and re.fullmatch(r"/api/escalations/[^/]+/review", path):
        return {"BankMind.Reviewer"}
    if method == "GET" and path in {
        "/api/customers",
        "/api/escalations",
        "/api/audit/verify",
        "/api/audit/ledger",
        "/api/accounting/ledger",
    }:
        return {"BankMind.Reader", "BankMind.Reviewer", "BankMind.Operator"}
    if method == "GET" and re.fullmatch(r"/api/escalations/[^/]+", path):
        return {"BankMind.Reader", "BankMind.Reviewer", "BankMind.Operator"}
    return set()


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/ready")
def readiness():
    """Readiness probe for orchestration. Unlike /health, this verifies storage."""
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ready", "database": "connected"}
    except Exception:
        logger.exception("Readiness check could not connect to the database")
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "unavailable"},
        )


@app.get("/api/auth/config")
def auth_config():
    if AUTH_MODE == "entra":
        return {
            "auth_mode": "entra",
            "tenant_id": ENTRA_TENANT_ID,
            "client_id": ENTRA_SPA_CLIENT_ID,
            "api_scope": ENTRA_API_SCOPE,
            "redirect_uri": ENTRA_REDIRECT_URI or None,
        }
    return {"auth_mode": "api_key"}


@app.get("/api/customers")
def list_customers():
    """Lightweight customer list for the dashboard's picker."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT customer_id, full_name, tier FROM customers ORDER BY full_name"
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/decide", response_model=Decision)
def decide(
    req: DecisionRequest,
    request: Request,
    response: Response,
    idempotency_key: Optional[str] = Header(None),
):
    if not get_customer(req.customer_id):
        raise HTTPException(
            status_code=404,
            detail=f"Customer '{req.customer_id}' was not found.",
        )

    # 1. Check idempotency key if provided
    request_hash = ""
    scoped_key = ""
    if idempotency_key:
        if not IDEMPOTENCY_KEY_PATTERN.fullmatch(idempotency_key):
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key must be 8-128 characters using letters, numbers, '.', '_' or '-'.",
            )
        authorization = request.headers.get("authorization", "")
        scoped_key = hashlib.sha256(
            f"{authorization}|{idempotency_key}".encode("utf-8")
        ).hexdigest()
        request_hash = hashlib.sha256(req.model_dump_json().encode("utf-8")).hexdigest()
        idempotency_state, existing = start_idempotency_request(
            scoped_key, request_hash
        )
        if idempotency_state == "conflict":
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key was already used with a different request.",
            )
        if idempotency_state == "processing":
            raise HTTPException(
                status_code=409,
                detail="The original request is still being processed.",
            )
        if idempotency_state == "completed":
            response.headers["X-Cache-Hit"] = "true"
            return Decision.model_validate_json(existing["response_body"])

    # 2. Execute decision via supervisor
    try:
        decision = conversations.remember(req, supervisor.handle_request(req))
        # 3. Store idempotency record if requested
        if idempotency_key:
            complete_idempotency_request(
                scoped_key, request_hash, decision.model_dump_json()
            )
        return decision
    except RuntimeError as e:
        if idempotency_key:
            fail_idempotency_request(scoped_key, request_hash)
        logger.exception("Decision processing failed")
        raise HTTPException(
            status_code=503,
            detail="The decision service is temporarily unavailable. Check server configuration and logs.",
        ) from e
    except Exception as e:
        if idempotency_key:
            fail_idempotency_request(scoped_key, request_hash)
        logger.exception("Unhandled error in /api/decide")
        raise HTTPException(
            status_code=500,
            detail="The decision could not be completed. Check server logs for details.",
        ) from e


@contextmanager
def _conversation_errors():
    try:
        yield
    except conversations.ConversationNotFound as e:
        raise HTTPException(status_code=404, detail="Conversation not found.") from e
    except conversations.ConversationClosed as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail="This conversation is too long. Please start a new request.",
        ) from e
    except RuntimeError as e:
        logger.exception("Conversation processing failed")
        raise HTTPException(
            status_code=503,
            detail="The decision service is temporarily unavailable. Please try again.",
        ) from e


@app.post("/api/conversations/{conversation_id}/reply", response_model=Decision)
def reply_to_conversation(conversation_id: str, body: ConversationReply):
    """Continues a request that was waiting for missing details."""
    with _conversation_errors():
        return conversations.reply(conversation_id, body.message)


@app.post("/api/conversations/{conversation_id}/accept", response_model=Decision)
def accept_conversation_offer(conversation_id: str):
    """Accepts the open counter-offer. Retrying returns the same result."""
    with _conversation_errors():
        return conversations.accept(conversation_id)


# ---------------------------------------------------------------------------
# Human-in-the-Loop (HITL) Escalation Management Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/escalations")
def list_escalations(
    status: Optional[str] = Query(
        default=None,
        pattern="^(pending|approved|rejected|overridden)$",
    )
):
    """Lists escalations for relationship managers and underwriters."""
    return get_escalations(status=status)


@app.get("/api/escalations/{case_id}")
def get_escalation(case_id: str):
    """Retrieves full case context for a specific escalation."""
    if not re.fullmatch(r"ESC-[A-Z0-9-]{6,128}", case_id):
        raise HTTPException(status_code=404, detail="Escalation case not found.")
    case = get_escalation_by_id(case_id)
    if not case:
        raise HTTPException(status_code=404, detail=f"Escalation case '{case_id}' not found.")
    return case


@app.post("/api/escalations/{case_id}/review")
def review_escalation(case_id: str, review: EscalationReviewRequest):
    """Allows a human underwriter or relationship manager to Approve, Reject,
    or Override an escalated case, executing terms and logging cryptographic audit records.
    """
    if not re.fullmatch(r"ESC-[A-Z0-9-]{6,128}", case_id):
        raise HTTPException(status_code=404, detail="Escalation case not found.")
    case = get_escalation_by_id(case_id)
    if not case:
        raise HTTPException(status_code=404, detail=f"Escalation case '{case_id}' not found.")

    if case["status"] != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Case '{case_id}' has already been reviewed with status '{case['status']}'."
        )

    terms = review.overridden_terms or {}
    allowed_terms = {
        "loan_rate_negotiation": ("new_rate", 0, 100),
        "fee_waiver": ("waived_amount", 0, 100_000_000),
        "credit_limit_increase": ("new_limit", 0, 100_000_000),
        "retention_offer": ("credit_amount", 0, 100_000_000),
    }
    if review.decision == "override":
        term_spec = allowed_terms.get(case["request_type"])
        if not term_spec:
            raise HTTPException(status_code=422, detail="This request type cannot be overridden.")
        term_name, minimum, maximum = term_spec
        if set(terms) != {term_name}:
            raise HTTPException(
                status_code=422,
                detail=f"Override must provide exactly one '{term_name}' value.",
            )
        value = terms[term_name]
        if not minimum <= value <= maximum:
            raise HTTPException(
                status_code=422,
                detail=f"'{term_name}' must be between {minimum} and {maximum}.",
            )
    elif terms:
        raise HTTPException(
            status_code=422,
            detail="Overridden terms are only accepted for an override decision.",
        )

    def execute_reviewed_action(conn, reviewed_case, reviewer_decision, overridden_terms):
        if reviewer_decision not in ("approve", "override"):
            return None

        customer_id = reviewed_case["customer_id"]
        req_type = reviewed_case["request_type"]
        context = reviewed_case["context"]
        requested = reviewed_case.get("requested_value")

        def approved_value(term_name, requested_term):
            """Never invent terms: without a known value the reviewer must set one."""
            value = terms.get(term_name, requested_term)
            if value is None or value <= 0:
                # Raising here rolls back the review, so the case stays pending.
                raise HTTPException(
                    status_code=422,
                    detail=f"This case has no usable requested terms. Use an override with a positive '{term_name}'.",
                )
            return float(value)

        if req_type == "loan_rate_negotiation":
            return execution_agent.execute_loan_rate_change(
                customer_id, context.get("loan_id"),
                approved_value("new_rate", requested or context.get("requested_rate")),
                conn=conn,
            )
        if req_type == "fee_waiver":
            return execution_agent.execute_fee_waiver(
                customer_id, context.get("fee_type") or "general",
                approved_value("waived_amount", requested or context.get("amount")),
                conn=conn,
                bank_error=bool(context.get("bank_error")),
            )
        if req_type == "credit_limit_increase":
            # requested_value is a percentage for this type, not a limit.
            new_limit = approved_value("new_limit", context.get("requested_new_limit"))
            try:
                return execution_agent.execute_credit_limit_change(
                    customer_id,
                    context.get("account_id"),
                    new_limit,
                    context.get("is_temporary", False),
                    conn=conn,
                )
            except LookupError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
        if req_type == "retention_offer":
            return execution_agent.execute_retention_credit(
                customer_id, approved_value("credit_amount", requested), conn=conn
            )
        return None

    updated, execution_result = resolve_escalation_atomically(
        case_id=case_id,
        reviewer_decision=review.decision,
        reviewer_notes=review.reviewer_notes,
        overridden_terms=review.overridden_terms,
        execute_callback=execute_reviewed_action,
    )
    if not updated:
        raise HTTPException(status_code=409, detail="This case has already been reviewed.")

    return {
        "case": updated,
        "execution": execution_result,
        "message": f"Case {case_id} successfully {review.decision}d by reviewer.",
    }


# ---------------------------------------------------------------------------
# Cryptographic Audit and Accounting Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/audit/verify", response_model=AuditVerificationResponse)
def verify_audit():
    """Mathematically verifies the SHA-256 hash chain of the entire audit ledger."""
    records = get_action_ledger(limit=None)
    is_valid, msg, broken_id = audit.verify_chain(records)
    return AuditVerificationResponse(
        valid=is_valid,
        message=msg,
        total_records=len(records),
        broken_at_id=broken_id,
    )


@app.get("/api/audit/ledger")
def view_audit_ledger(limit: int = Query(default=50, ge=1, le=500)):
    """Returns raw cryptographically chained action records."""
    return get_action_ledger(limit=limit)


@app.get("/api/accounting/ledger")
def view_general_ledger(transaction_id: Optional[str] = None):
    """Returns balanced double-entry General Ledger journal records."""
    return get_general_ledger_entries(tx_id=transaction_id)


_FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if _FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(_FRONTEND_DIR), html=True), name="dashboard")
