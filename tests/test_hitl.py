"""Tests for Human-in-the-Loop (HITL) escalation queue and Underwriter Review."""
from fastapi.testclient import TestClient

from app.database import init_schema, get_escalations, get_action_ledger, resolve_escalation
from app.agents import escalation_agent
from app.main import app

_TEST_API_KEY = "t" * 40
_AUTH_HEADERS = {"Authorization": f"Bearer {_TEST_API_KEY}"}


def _client(monkeypatch):
    monkeypatch.setattr("app.main.AUTH_MODE", "api_key")
    monkeypatch.setattr("app.main.BANKMIND_API_KEY", _TEST_API_KEY)
    return TestClient(app)


class TestHITLEscalationWorkflow:
    def test_idempotency_request_lifecycle_blocks_processing_duplicates(
        self, monkeypatch, tmp_path
    ):
        from app.database import (
            start_idempotency_request,
            complete_idempotency_request,
            init_schema,
        )

        db_path = tmp_path / "idempotency_lifecycle.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()

        assert start_idempotency_request("scoped-key", "hash-a") == ("started", None)
        assert start_idempotency_request("scoped-key", "hash-a")[0] == "processing"
        assert start_idempotency_request("scoped-key", "hash-b")[0] == "conflict"

        complete_idempotency_request("scoped-key", "hash-a", '{"status":"ok"}')
        state, existing = start_idempotency_request("scoped-key", "hash-a")
        assert state == "completed"
        assert existing["response_body"] == '{"status":"ok"}'

    def test_escalation_can_only_be_resolved_once(self, monkeypatch, tmp_path):
        db_path = tmp_path / "hitl_once_test.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()
        esc = escalation_agent.escalate(
            customer_id="CUST1005",
            request_type="fee_waiver",
            reasons=["Needs human review."],
            context={"fee_type": "maintenance", "amount": 120.0},
        )

        first = resolve_escalation(esc["case_id"], "reject", "Not approved.")
        second = resolve_escalation(esc["case_id"], "approve", "Retry.")
        assert first["status"] == "rejected"
        assert second is None

    def test_override_requires_supported_bounded_terms(self, monkeypatch, tmp_path):
        db_path = tmp_path / "hitl_validation_test.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()
        client = _client(monkeypatch)
        esc = escalation_agent.escalate(
            customer_id="CUST1005",
            request_type="fee_waiver",
            reasons=["Requested fee waiver exceeds standard authority."],
            context={"fee_type": "maintenance", "amount": 120.0},
        )

        response = client.post(f"/api/escalations/{esc['case_id']}/review", json={
            "decision": "override",
            "reviewer_notes": "Approved as an exception.",
            "overridden_terms": {"waived_amount": -1},
        }, headers=_AUTH_HEADERS)
        assert response.status_code == 422
        assert get_escalations(status="pending")[0]["case_id"] == esc["case_id"]

    def test_reviewer_notes_must_not_be_whitespace(self, monkeypatch, tmp_path):
        db_path = tmp_path / "hitl_notes_test.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()
        client = _client(monkeypatch)
        esc = escalation_agent.escalate(
            customer_id="CUST1005",
            request_type="fee_waiver",
            reasons=["Requested fee waiver exceeds standard authority."],
            context={"fee_type": "maintenance", "amount": 120.0},
        )

        response = client.post(f"/api/escalations/{esc['case_id']}/review", json={
            "decision": "reject",
            "reviewer_notes": "   ",
        }, headers=_AUTH_HEADERS)

        assert response.status_code == 422
        assert get_escalations(status="pending")[0]["case_id"] == esc["case_id"]

    def test_escalation_creates_pending_case(self, monkeypatch, tmp_path):
        db_path = tmp_path / "hitl_test.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()

        res = escalation_agent.escalate(
            customer_id="CUST1004",
            request_type="loan_rate_negotiation",
            reasons=["Credit score 550 is below policy floor."],
            context={"requested_rate": 6.5, "loan_id": "LOAN101"},
        )
        assert res["status"] == "escalated"
        assert res["case_id"].startswith("ESC-")

        # Verify case is in escalation queue
        pending = get_escalations(status="pending")
        assert len(pending) == 1
        assert pending[0]["case_id"] == res["case_id"]
        assert pending[0]["customer_id"] == "CUST1004"

    def test_underwriter_approval_via_api(self, monkeypatch, tmp_path):
        db_path = tmp_path / "hitl_api_test.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()

        from app.database import get_conn
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO customers
                   (customer_id, full_name, tier, credit_score, account_status,
                    relationship_start_date, has_active_delinquency)
                   VALUES ('CUST1005', 'Vikram Mehta', 'gold', 740, 'active', '2019-01-01', 0)"""
            )

        client = _client(monkeypatch)

        # 1. Trigger an escalation
        esc = escalation_agent.escalate(
            customer_id="CUST1005",
            request_type="fee_waiver",
            reasons=["Requested fee waiver $120 exceeds standard tier allowance."],
            context={"fee_type": "maintenance", "amount": 120.0},
        )
        case_id = esc["case_id"]

        # 2. Underwriter inspects list of pending escalations
        resp = client.get("/api/escalations?status=pending", headers=_AUTH_HEADERS)
        assert resp.status_code == 200
        cases = resp.json()
        assert any(c["case_id"] == case_id for c in cases)

        # 3. Underwriter reviews and overrides/approves the waiver
        review_resp = client.post(f"/api/escalations/{case_id}/review", json={
            "decision": "override",
            "reviewer_notes": "High net-worth customer relationship, approved as one-time exception.",
            "overridden_terms": {"waived_amount": 100.0},
        }, headers=_AUTH_HEADERS)
        assert review_resp.status_code == 200
        data = review_resp.json()
        assert data["case"]["status"] == "overridden"
        assert data["execution"]["status"] == "executed"
        assert data["execution"]["amount"] == 100.0

        # 4. Verify cryptographic ledger was updated
        ledger = get_action_ledger()
        assert len(ledger) >= 2  # Escalation log + Execution log

    def test_idempotency_header_prevents_duplicate_processing(self, monkeypatch, tmp_path):
        db_path = tmp_path / "idemp_test.db"
        monkeypatch.setattr("app.database.DATABASE_PATH", db_path)
        init_schema()

        from app.database import get_conn
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO customers
                   (customer_id, full_name, tier, credit_score, account_status,
                    relationship_start_date, has_active_delinquency)
                   VALUES ('CUST1001', 'Ananya Rao', 'gold', 742, 'active', '2018-01-01', 0)"""
            )

        client = _client(monkeypatch)

        call_count = 0
        from app.models import Decision, RequestType

        def _mock_handle(req, max_turns=8):
            nonlocal call_count
            call_count += 1
            return Decision(
                customer_id=req.customer_id,
                request_type=RequestType.FEE_WAIVER,
                outcome="approved",
                terms={"waived_amount": 25.0},
                reasoning="Approved fee waiver.",
                policy_citations=[],
                trace=[],
            )

        monkeypatch.setattr("app.agents.supervisor.handle_request", _mock_handle)

        payload = {
            "customer_id": "CUST1001",
            "request_type": "fee_waiver",
            "customer_message": "Please waive my late fee.",
            "requested_value": 25.0,
        }
        headers = {**_AUTH_HEADERS, "Idempotency-Key": "test-key-12345"}

        # First call
        resp1 = client.post("/api/decide", json=payload, headers=headers)
        assert resp1.status_code == 200
        assert resp1.headers.get("X-Cache-Hit") is None
        assert call_count == 1

        # Second call with same idempotency key
        resp2 = client.post("/api/decide", json=payload, headers=headers)
        assert resp2.status_code == 200
        assert resp2.headers.get("X-Cache-Hit") == "true"
        assert resp2.json()["outcome"] == "approved"
        # Crucial: Supervisor handle_request was NOT called a second time
        assert call_count == 1

        changed_payload = {**payload, "requested_value": 50.0}
        resp3 = client.post("/api/decide", json=changed_payload, headers=headers)
        assert resp3.status_code == 409
        assert resp3.json()["detail"] == "Idempotency-Key was already used with a different request."
        assert resp3.headers.get("X-Cache-Hit") is None
        assert call_count == 1
