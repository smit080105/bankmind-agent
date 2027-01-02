"""Lets a customer answer a question or accept an offer without starting over.

A conversation is stored while the outcome is `needs_information` or
`counter_offer`. The client only ever sends the conversation ID and, for
replies, a message: the request and the offered terms stay on the server.

Claiming a conversation is atomic, so two clicks can't accept an offer twice.
"""
import datetime
import json
import re
import uuid

from app import database as db
from app.agents import supervisor
from app.agents.assessment import assess_request
from app.agents.claims import NO_PROOF
from app.agents.decision_session import accept_offer
from app.models import Decision, DecisionRequest
from app.security.sanitizer import PIISanitizer

_OPEN_OUTCOMES = ("needs_information", "counter_offer")


class ConversationNotFound(Exception):
    pass


class ConversationClosed(Exception):
    """The conversation can't take this step (any more)."""


def remember(req: DecisionRequest, decision: Decision,
             conversation_id: str | None = None) -> Decision:
    """Stores the state the next step needs, if there can be one."""
    is_open = decision.outcome in _OPEN_OUTCOMES
    if not is_open and conversation_id is None:
        return decision
    conversation_id = conversation_id or uuid.uuid4().hex
    decision = decision.model_copy(
        update={"conversation_id": conversation_id if is_open else None}
    )
    stored = req.model_copy(
        update={"customer_message": PIISanitizer.redact(req.customer_message)}
    )
    now = datetime.datetime.now().isoformat()
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO conversations
               (conversation_id, request, decision, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(conversation_id) DO UPDATE SET
                   request = excluded.request, decision = excluded.decision,
                   status = excluded.status, updated_at = excluded.updated_at""",
            (conversation_id, stored.model_dump_json(), decision.model_dump_json(),
             "open" if is_open else "closed", now, now),
        )
    return decision


def reply(conversation_id: str, message: str) -> Decision:
    req, last, status = _load(conversation_id)
    if status != "open" or last.outcome != "needs_information":
        raise ConversationClosed("This conversation isn't waiting for a reply.")

    found = extract_details(req, message)
    # Re-validated so a long exchange can't exceed the normal message limit.
    updated = DecisionRequest(**{
        **req.model_dump(),
        **found,
        "customer_message": f"{req.customer_message}\n{message}",
    })
    _claim(conversation_id)
    try:
        decision = supervisor.handle_request(updated)
    except RuntimeError:
        # Raised only when nothing was written, so the customer can try again.
        _set_status(conversation_id, "open")
        raise
    return remember(updated, decision, conversation_id)


def accept(conversation_id: str) -> Decision:
    req, last, status = _load(conversation_id)
    if status == "closed" and last.outcome == "approved":
        return last  # a retry after a lost response
    if status != "open" or last.outcome != "counter_offer":
        raise ConversationClosed("There is no open offer to accept.")

    accepted = req.model_copy(update={"requested_value": _offered_value(last.terms)})
    _claim(conversation_id)
    return remember(accepted, accept_offer(accepted), conversation_id)


def _offered_value(terms: dict) -> float:
    """The offer expressed the way `requested_value` is for that request type."""
    for key in ("offered_rate", "granted_credit", "granted_increase_pct", "waived_amount"):
        if key in terms:
            return terms[key]
    raise ConversationClosed("There is no open offer to accept.")


def _load(conversation_id: str) -> tuple[DecisionRequest, Decision, str]:
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
    if not row:
        raise ConversationNotFound()
    return (
        DecisionRequest(**json.loads(row["request"])),
        Decision(**json.loads(row["decision"])),
        row["status"],
    )


def _claim(conversation_id: str):
    with db.get_conn() as conn:
        claimed = conn.execute(
            """UPDATE conversations SET status = 'processing'
               WHERE conversation_id = ? AND status = 'open'""", (conversation_id,)
        ).rowcount
    if not claimed:
        raise ConversationClosed("This conversation is already being processed.")


def _set_status(conversation_id: str, status: str):
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE conversations SET status = ? WHERE conversation_id = ?",
            (status, conversation_id),
        )


# ---------------------------------------------------------------------------
# Reading missing details out of a reply
# ---------------------------------------------------------------------------
# Deliberately rule-based: these values drive what gets executed, so anything
# unclear is left out and the customer is asked again.

_FEE_TYPES = {
    "overdraft": r"over\s?draft",
    "late_payment": r"late(?:\s+payment)?",
    "atm": r"atm|cash\s+withdrawal",
    "maintenance": r"maintenance",
    "foreign_transaction": r"foreign(?:\s+transaction)?",
}
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_AMOUNT = r"\d[\d,]*(?:\.\d+)?"
_NOT_AN_AMOUNT = re.compile(
    rf"\b{_MONTH}\s+\d+\b"                       # March 12
    rf"|\b\d+(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b"  # 12 March, 12th of March
    r"|\b\d+(?:st|nd|rd|th)\b"
    r"|\b\d+(?:[/:-]\d+)+\b"                     # dates and times
    r"|\b\d+\s*(?:hour|day|week|month|year|time)s?\b",
    re.IGNORECASE,
)


_PROOF_REFERENCE = re.compile(
    r"\b(?:ref(?:erence)?|letter|document|offer\s+(?:number|no|id|ref(?:erence)?))\b"
    r"(?:\s*(?:number|no|id|code|is|[.:#]))*\s*((?=[\w/-]*\d)[A-Za-z0-9][\w/-]{3,})(?!\s*%|\.\d)",
    re.IGNORECASE,
)
_NO_PROOF = re.compile(
    r"\b(?:don't|do not|didn't|did not|haven't|have not)\s+(?:have|get|got|keep|kept)\b"
    r"|\b(?:can't|cannot|can not|unable to)\s+(?:provide|share|show|get|prove|find)\b"
    r"|\bno\s+(?:proof|reference|letter|document|paperwork|written)\b"
    r"|\bnothing in writing\b|\b(?:only|just)\s+verbal\b",
    re.IGNORECASE,
)


def _proof(text: str) -> str | None:
    """The reference is recorded for staff to check; nothing here verifies it."""
    reference = _PROOF_REFERENCE.search(text)
    if reference:
        return reference[1]
    return NO_PROOF if _NO_PROOF.search(text.replace("’", "'")) else None


def extract_details(req: DecisionRequest, message: str) -> dict:
    """Returns only the missing fields that the message states clearly."""
    text = PIISanitizer.redact(message)
    found = {}
    for field in assess_request(req)["missing_fields"]:
        if field == "loan_id":
            value = _pick(text, db.get_loans(req.customer_id), "loan_id", "loan_type")
        elif field == "account_id":
            value = _pick(text, db.get_accounts(req.customer_id), "account_id", "account_type")
        elif field == "fee_type":
            matches = [
                name for name, pattern in _FEE_TYPES.items()
                if re.search(rf"\b(?:{pattern})\b", text, re.IGNORECASE)
            ]
            value = matches[0] if len(matches) == 1 else None
        elif field == "requested_value":
            value = _number(text, percent=req.request_type.value == "credit_limit_increase")
        elif field == "competitor_proof":
            value = _proof(text)
        else:
            value = None
        if value is not None:
            found[field] = value
    return found


def _pick(text: str, items: list[dict], id_key: str, type_key: str) -> str | None:
    """Matches one of the customer's own items by ID, or by type if unambiguous."""
    by_id = [
        i[id_key] for i in items
        if re.search(rf"\b{re.escape(i[id_key])}\b", text, re.IGNORECASE)
    ]
    if by_id:
        return by_id[0] if len(by_id) == 1 else None
    if re.search(r"\b(?:LOAN|ACC)\d+\b", text, re.IGNORECASE):
        return None  # named an ID that isn't theirs; don't guess another
    by_type = [
        i[id_key] for i in items
        if re.search(rf"\b{re.escape(i[type_key].replace('_', ' '))}\b", text, re.IGNORECASE)
    ]
    return by_type[0] if len(by_type) == 1 else None


def _number(text: str, percent: bool) -> float | None:
    text = re.sub(r"\b(?:LOAN|ACC)\d+\b", " ", text, flags=re.IGNORECASE)
    if re.search(r"\d\s*(?:k|lakhs?|lacs?|crores?|m|million|thousand)\b", text, re.IGNORECASE):
        return None
    marked = (
        rf"({_AMOUNT})\s*(?:%|per\s?cent\b)" if percent
        else rf"(?:₹|\brs\.?|\binr)\s*({_AMOUNT})|({_AMOUNT})\s*(?:rupees?|rs|inr)\b"
    )
    matches = [next(g for g in m.groups() if g) for m in re.finditer(marked, text, re.IGNORECASE)]
    is_marked = bool(matches)
    if not is_marked:
        matches = re.findall(_AMOUNT, _NOT_AN_AMOUNT.sub(" ", text))
    values = {float(m.replace(",", "")) for m in matches}
    if len(values) != 1:
        return None
    value = values.pop()
    if percent and not is_marked and value > 100:
        return None  # more likely a target limit than a percentage
    return value if value > 0 else None
