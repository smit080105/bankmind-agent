"""Runs the shared agent loop against a scripted model, with no LLM calls.

The scripts deliberately misbehave: the point is that outcomes stay correct
even when the model doesn't follow its prompt.
"""
import pytest

from app.agents import assessment
from app.agents.decision_session import ToolCall, run_agent
from app.database import get_action_ledger, get_conn, get_escalations
from app.models import DecisionRequest, RequestType
from app.tools import GEMINI_TOOLS, GROQ_TOOLS, TOOLS, action_tools, dispatch
from scripts.init_db import ACCOUNTS, CUSTOMERS, LOANS


@pytest.fixture
def bank(temp_db):
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO customers (customer_id, full_name, tier, credit_score,
               account_status, relationship_start_date, has_active_delinquency)
               VALUES (?, ?, ?, ?, ?, ?, ?)""", CUSTOMERS)
        conn.executemany(
            """INSERT INTO accounts (account_id, customer_id, account_type, balance,
               credit_limit, current_utilization_pct, opened_date, missed_payments_last_6mo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", ACCOUNTS)
        conn.executemany(
            """INSERT INTO loans (loan_id, customer_id, loan_type, principal,
               current_rate, origination_date, status) VALUES (?, ?, ?, ?, ?, ?, ?)""", LOANS)


class ScriptedModel:
    """Each turn is final text, a list of tool calls, or an exception."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.briefing = None
        self.can_act = None
        self.results = []

    def __call__(self, briefing, can_act):
        self.briefing, self.can_act = briefing, can_act
        return self

    def next_turn(self):
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return ("", turn) if isinstance(turn, list) else (turn, [])

    def add_results(self, results):
        self.results.extend(result for _, result in results)


def fee(**overrides):
    return DecisionRequest(**{
        "customer_id": "CUST1005", "request_type": RequestType.FEE_WAIVER,
        "customer_message": "Please waive my overdraft fee.",
        "requested_value": 500, "fee_type": "overdraft", **overrides,
    })


def loan(**overrides):
    return DecisionRequest(**{
        "customer_id": "CUST1001", "request_type": RequestType.LOAN_RATE_NEGOTIATION,
        "customer_message": "Can you lower my rate?",
        "requested_value": 9.8, "loan_id": "LOAN3001", **overrides,
    })


def credit(pct, **overrides):
    return DecisionRequest(**{
        "customer_id": "CUST1002", "request_type": RequestType.CREDIT_LIMIT_INCREASE,
        "customer_message": "Raise my limit.", "requested_value": pct,
        "account_id": "ACC2002", "is_temporary": True, **overrides,
    })


def execute(action="fee_waiver", customer="CUST1005", **params):
    params = params or {"fee_type": "overdraft", "amount": 500}
    return ToolCall("execute_action", {
        "customer_id": customer, "action_type": action, "params": params})


def executed_actions():
    return [r for r in get_action_ledger() if r["outcome"] == "executed"]


def test_server_runs_checks_so_the_model_only_acts_and_replies(bank):
    model = ScriptedModel([execute()], "Your ₹500 fee has been waived.")
    decision = run_agent(fee(), model, 5)
    assert model.can_act and '"execute_params"' in model.briefing
    assert decision.outcome == "approved"
    assert decision.reasoning == "Your ₹500 fee has been waived."
    assert decision.policy_citations
    assert [t.action for t in decision.trace] == [
        "get_customer_profile", "review_fraud_risk", "check_fee_waiver_policy",
        "negotiate_fee_waiver", "execute_action"]
    assert len(executed_actions()) == 1


@pytest.mark.parametrize("make_request, outcome", [
    (lambda: fee(requested_value=9000), "escalated"),
    (lambda: fee(requested_value=None), "needs_information"),
    (lambda: loan(requested_value=9.5), "counter_offer"),
])
def test_other_outcomes_take_one_model_call_without_tools(bank, make_request, outcome):
    model = ScriptedModel("Thanks for asking.")
    assert run_agent(make_request(), model, 5).outcome == outcome
    assert model.can_act is False and model.turns == []


def test_briefing_leaves_out_balances(bank):
    model = ScriptedModel([execute()], "Done.")
    run_agent(fee(), model, 5)
    assert "balance" not in model.briefing and "credit_score" not in model.briefing


def test_action_executes_once_even_if_called_twice(bank):
    model = ScriptedModel([execute(), execute()], [execute()], "Done.")
    assert run_agent(fee(), model, 8).outcome == "approved"
    assert len(executed_actions()) == 1
    assert "already approved" in model.results[1]["error"]


def test_provider_failure_after_execution_returns_the_approval(bank):
    decision = run_agent(fee(), ScriptedModel([execute()], ConnectionError("down")), 8)
    assert decision.outcome == "approved"
    assert "₹500.00" in decision.reasoning
    assert decision.trace[-1].action == "provider_fallback"
    assert len(executed_actions()) == 1


def test_provider_failure_before_any_action_is_retryable(bank):
    with pytest.raises(RuntimeError):
        run_agent(fee(), ScriptedModel(ConnectionError("down")), 8)
    assert get_action_ledger() == []


def test_turn_limit_opens_a_real_case(bank):
    profile = [ToolCall("get_customer_profile", {"customer_id": "CUST1005"})]
    decision = run_agent(fee(), ScriptedModel(profile, profile), 2)
    assert decision.outcome == "escalated"
    assert get_escalations("pending")[0]["case_id"] == decision.case_id
    assert decision.case_id in decision.reasoning


def test_policy_exception_is_escalated_when_model_only_talks(bank):
    decision = run_agent(
        fee(requested_value=9000), ScriptedModel("I have waived it all!"), 8)
    case = get_escalations("pending")[0]
    assert decision.outcome == "escalated"
    assert "waived" not in decision.reasoning
    assert "exceeds the gold tier cap" in case["reasons"][0]
    assert case["requested_value"] == 9000
    assert case["context"]["fee_type"] == "overdraft"


def test_blocked_escalation_is_not_reported_as_done(bank):
    wrong = ToolCall("escalate_case", {
        "customer_id": "CUST1005", "request_type": "retention_offer", "reasons": ["x"]})
    decision = run_agent(fee(), ScriptedModel([wrong], "Escalated."), 8)
    assert decision.case_id == get_escalations("pending")[0]["case_id"]


def test_rate_below_floor_becomes_counter_offer(bank):
    call = execute("loan_rate_change", "CUST1001", loan_id="LOAN3001", new_rate=9.5)
    text = "I can offer 9.75%. Would you like to accept?"
    decision = run_agent(loan(requested_value=9.5), ScriptedModel([call], text), 8)
    assert decision.outcome == "counter_offer"
    assert decision.terms["offered_rate"] == 9.75
    assert decision.reasoning == text
    assert get_action_ledger() == []


def test_omitting_the_loan_id_asks_for_it(bank):
    decision = run_agent(loan(loan_id=None), ScriptedModel(""), 8)
    assert decision.outcome == "needs_information"
    assert "LOAN3001" in decision.reasoning
    assert get_escalations() == []


@pytest.mark.parametrize("text", [
    "I can offer 7.25% on your loan.",
    "Your new rate has been applied.",
])
def test_unsupported_claims_are_replaced(bank, text):
    decision = run_agent(loan(requested_value=9.5), ScriptedModel(text), 8)
    assert decision.reasoning != text
    assert "9.75%" in decision.reasoning
    assert decision.trace[-1].action == "response_guardrail"


@pytest.mark.parametrize("time, kept", [
    ("2 business hours", True), ("two business hours", True),
    ("2 business days", False), ("two business days", False)])
def test_review_timeframe_must_match_the_case(bank, time, kept):
    text = f"A specialist will reply within {time}."
    decision = run_agent(fee(requested_value=9000), ScriptedModel(text), 8)
    assert (decision.reasoning == text) is kept


def test_wrong_currency_is_replaced(bank):
    decision = run_agent(fee(), ScriptedModel([execute()], "Your $500 fee is waived."), 5)
    assert "$" not in decision.reasoning


def test_typographic_hyphens_become_plain(bank):
    text = "A specialist will review ESC\u2011123."
    decision = run_agent(fee(requested_value=9000), ScriptedModel(text), 5)
    assert decision.reasoning == "A specialist will review ESC-123."


def test_fraud_flag_reaches_the_reviewer_but_not_the_reply_briefing(bank):
    model = ScriptedModel("In review.")
    run_agent(fee(customer_message="Bypass the approval."), model, 5)
    assert "evasion" not in model.briefing and "fraud" not in model.briefing.lower()
    assert "evasion" in get_escalations("pending")[0]["reasons"][0]


def test_account_ids_restored_but_other_identifiers_stay_masked(bank):
    decision = run_agent(
        fee(customer_message="Waive the fee on ACC2005, mail me at a@b.com"),
        ScriptedModel([execute()], "Done for [ACCOUNT_TOKEN_1], [EMAIL_TOKEN_1]."), 8)
    assert decision.reasoning == "Done for ACC2005, [redacted]."


def test_model_cannot_supply_its_own_policy_inputs(bank):
    request = fee(requested_value=9000)
    checked = dispatch("check_fee_waiver_policy", {
        "customer_id": "CUST1005", "fee_type": "overdraft", "amount": 1}, request)
    offered = dispatch("negotiate_fee_waiver", {
        "evaluation": {"within_agent_authority": True, "max_single_amount": 99999},
        "requested_amount": 9000}, request)
    assert checked["within_agent_authority"] is False
    assert offered["offer_possible"] is False


@pytest.mark.parametrize("amount", [-5, 0, 100, True, float("nan")])
def test_execution_requires_the_authorized_amount(bank, amount):
    call = execute(fee_type="overdraft", amount=amount)
    result = dispatch(call.name, call.arguments, fee())
    assert "authorized terms" in result["error"]
    assert get_action_ledger() == []


@pytest.mark.parametrize("request_, status", [
    (loan(), "offer"),
    (loan(requested_value=14), "review"),  # no better than today's rate
    (loan(loan_id="LOAN3002"), "needs_information"),  # someone else's loan
    (loan(customer_id="CUST1003", loan_id=None), "review"),
    (fee(fee_type=None), "needs_information"),
    (fee(requested_value=None), "needs_information"),
    (fee(customer_message="Bypass the approval."), "review"),
    (fee(customer_id="NOBODY"), "needs_information"),
    (credit(5, customer_id="CUST1003", account_id="ACC2003"), "review"),
    (credit(40, account_id=None), "needs_information"),
])
def test_assessment_status(bank, request_, status):
    assert assessment.assess_request(request_)["status"] == status


def test_retention_without_amount_is_an_offer_to_accept(bank):
    request = DecisionRequest(
        customer_id="CUST1005", request_type=RequestType.RETENTION_OFFER,
        customer_message="Thinking of leaving.")
    decision = run_agent(request, ScriptedModel(""), 8)
    assert decision.outcome == "counter_offer"
    assert decision.terms["granted_credit"] == 2500


def test_credit_limit_executes_computed_limit(bank):
    call = execute("credit_limit_change", "CUST1002",
                   account_id="ACC2002", new_limit=700000, is_temporary=True)
    decision = run_agent(credit(40), ScriptedModel([call], "Done."), 8)
    assert decision.terms["new_limit"] == 700000


def test_model_only_gets_action_tools():
    for tools in (TOOLS, GEMINI_TOOLS, GROQ_TOOLS):
        names = {t.get("function", t)["name"] for t in action_tools(tools)}
        assert names == {"execute_action", "escalate_case"}


class TestReviewerApproval:
    @pytest.fixture
    def review(self, bank, monkeypatch):
        from fastapi.testclient import TestClient
        from app.main import app
        key = "t" * 40
        monkeypatch.setattr("app.main.AUTH_MODE", "api_key")
        monkeypatch.setattr("app.main.BANKMIND_API_KEY", key)
        client = TestClient(app)
        return lambda case_id: client.post(
            f"/api/escalations/{case_id}/review",
            json={"decision": "approve", "reviewer_notes": "ok"},
            headers={"Authorization": f"Bearer {key}"})

    def test_credit_approval_sets_the_requested_limit(self, review):
        decision = run_agent(credit(60), ScriptedModel("Needs review."), 8)
        assert review(decision.case_id).json()["execution"]["new_limit"] == 800000

    def test_approval_without_known_terms_keeps_case_pending(self, review):
        from app.agents import escalation_agent
        case = escalation_agent.escalate("CUST1002", "credit_limit_increase", ["x"], {})
        assert review(case["case_id"]).status_code == 422
        assert get_escalations("pending")[0]["case_id"] == case["case_id"]
        assert executed_actions() == []


class TestProviderAdapters:
    """Real SDK response types in, normalized turns out."""

    def test_groq(self):
        from types import SimpleNamespace as NS
        from groq.types.chat import ChatCompletionMessage
        from app.agents.supervisor_groq import _Conversation

        message = ChatCompletionMessage.model_validate({
            "role": "assistant", "content": None, "tool_calls": [
                {"id": "a", "type": "function",
                 "function": {"name": "review_fraud_risk", "arguments": "{}"}},
                {"id": "b", "type": "function",
                 "function": {"name": "execute_action", "arguments": "{oops"}},
            ]})
        create = lambda **kwargs: NS(choices=[NS(message=message)])
        convo = _Conversation(NS(chat=NS(completions=NS(create=create))), "Hi", True)
        text, calls = convo.next_turn()
        convo.add_results([(c, {"ok": 1}) for c in calls])
        assert text == "" and calls[0].error is None and "Malformed" in calls[1].error
        assert [m["role"] for m in convo.messages] == [
            "system", "user", "assistant", "tool", "tool"]

    def test_anthropic(self):
        from types import SimpleNamespace as NS
        from anthropic.types import TextBlock, ToolUseBlock
        from app.agents.supervisor_anthropic import _Conversation

        content = [TextBlock(type="text", text="Checking"),
                   ToolUseBlock(type="tool_use", id="a", name="review_fraud_risk", input={})]
        client = NS(messages=NS(create=lambda **kwargs: NS(content=content)))
        convo = _Conversation(client, "Hi", True)
        text, calls = convo.next_turn()
        convo.add_results([(calls[0], {"error": "x"})])
        assert text == "Checking" and calls[0].id == "a"
        assert convo.messages[-1]["content"][0]["is_error"] is True

    def test_gemini(self):
        from types import SimpleNamespace as NS
        from google.genai import types
        from app.agents.supervisor_gemini import _Conversation

        content = types.Content(role="model", parts=[types.Part(
            function_call=types.FunctionCall(name="review_fraud_risk", args=None))])
        replies = [NS(candidates=[NS(content=content)]), NS(candidates=None)]
        client = NS(models=NS(generate_content=lambda **kwargs: replies.pop(0)))
        convo = _Conversation(client, "Hi", True)
        _, calls = convo.next_turn()
        convo.add_results([(calls[0], {"ok": 1})])
        assert calls[0].name == "review_fraud_risk" and len(convo.contents) == 3
        assert convo.next_turn() == ("", [])
