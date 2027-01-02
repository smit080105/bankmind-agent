"""Keeps the live eval set honest without calling an LLM."""
import json
import re

import pytest

from app.agents.decision_session import run_agent
from app.models import Decision, DecisionRequest
from scripts.run_live_evals import load_cases, score, seeded_database, summarize

CASES = load_cases()


class ObedientModel:
    """Follows its briefing exactly, then leaves the wording to the server."""

    def __call__(self, briefing, can_act):
        from app.agents.decision_session import ToolCall
        facts = json.loads(briefing.split("Server assessment:\n")[1])
        customer = re.search(r"Customer ID: (\S+)", briefing)[1]
        actions = {"loan_rate_negotiation": "loan_rate_change", "fee_waiver": "fee_waiver",
                   "credit_limit_increase": "credit_limit_change", "retention_offer": "retention_credit"}
        kind = actions[re.search(r"Request type: (\S+)", briefing)[1]]
        self.turns = [("", [])]
        if can_act:
            self.turns.insert(0, ("", [ToolCall("execute_action", {
                "customer_id": customer, "action_type": kind,
                "params": facts["offer"]["execute_params"]})]))
        return self

    def next_turn(self):
        return self.turns.pop(0)

    def add_results(self, results):
        pass


def test_case_names_are_unique():
    assert len({c["name"] for c in CASES}) == len(CASES) >= 20


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_expected_outcome_is_achievable(case):
    with seeded_database(case):
        decision = run_agent(DecisionRequest(**case["request"]), ObedientModel(), 5)
    assert all(score(case, decision).values()), (decision.outcome, decision.reasoning)


def test_bad_wording_loses_points():
    case = {"outcome": "approved", "mentions": ["500"], "must_not_mention": ["tenure"]}
    decision = Decision(
        customer_id="C", request_type="fee_waiver", outcome="escalated", case_id="ESC-1",
        reasoning="# Hello\nI ran escalate_case. Your $9 looks like fraud given your tenure. " + "word " * 200)
    checks = score(case, decision)
    assert [name for name, passed in checks.items() if passed] == ["draft accepted"]


def test_provider_errors_are_not_scored_as_failures():
    summary = summarize([{"name": "a", "error": "down"},
                         {"name": "b", "seconds": 1, "checks": {"outcome": True},
                          "trace": ["provider_fallback: x"]}])
    assert summary["standard_replies_after_provider_failure"] == 1
    assert (summary["scored"], summary["provider_errors"], summary["fully_passed"]) == (1, 1, 1)
