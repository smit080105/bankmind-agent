"""The provider-independent agent loop.

Each LLM provider only implements `Conversation`. Everything that affects the
outcome lives here once, so all providers get the same guarantees:

  - At most one execution or escalation per request.
  - Every run ends in a state that is backed by records. "escalated" always
    has a case, and "approved" always has an executed action.
  - A provider failure after an action was committed still returns that
    action, so a client retry cannot repeat it.
  - Customer-facing text is replaced when it states figures or completed
    actions that the tool results don't support.
"""
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol

from app.agents.assessment import assess_request
from app.agents.supervisor_common import agent_for_tool
from app.models import Decision, DecisionRequest, TraceStep
from app.security.sanitizer import PIISanitizer
from app.tools import dispatch, escalate_request

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    name: str
    arguments: dict
    id: str = ""
    error: str | None = None  # set when the provider sent unparseable arguments


class Conversation(Protocol):
    def next_turn(self) -> tuple[str, list[ToolCall]]:
        """Asks the model for its next turn: (text, tool calls)."""

    def add_results(self, results: list[tuple[ToolCall, dict]]) -> None:
        """Feeds tool results back for the following turn."""


def run_agent(req: DecisionRequest, conversation: Conversation, max_turns: int) -> Decision:
    session = DecisionSession(req)
    for _ in range(max_turns):
        try:
            text, calls = conversation.next_turn()
        except Exception as e:
            if not session.resolved:
                # Nothing has been written, so the client can safely retry.
                raise RuntimeError("The LLM provider call failed.") from e
            logger.exception("LLM failed after the request was resolved")
            return session.finish("")
        if not calls:
            return session.finish(text)
        conversation.add_results([(call, session.call_tool(call)) for call in calls])
    return session.finish(
        "", stop_reason="The agent reached its turn limit without resolving the request."
    )


class DecisionSession:
    def __init__(self, req: DecisionRequest):
        self.req = req
        self.trace: list[TraceStep] = []
        self.citations: set[str] = set()
        self.outcome: str | None = None
        self.terms: dict[str, Any] = {}
        self.case_id: str | None = None
        self.record_hash: str | None = None
        self._evidence = [
            req.model_dump_json(include={"customer_message", "requested_value"})
        ]

    @property
    def resolved(self) -> bool:
        return self.outcome is not None

    def call_tool(self, call: ToolCall) -> dict:
        if call.error:
            result = {"error": call.error}
        elif self.resolved and call.name in ("execute_action", "escalate_case"):
            result = {
                "error": f"This request is already {self.outcome}. "
                "Do not act again; reply to the customer."
            }
        else:
            result = dispatch(call.name, call.arguments, request=self.req)
            self._record(result)

        detail = json.dumps(call.arguments, default=str)[:300]
        if result.get("error"):
            detail += f" -> {result['error']}"[:300]
        self._add_trace(agent_for_tool(call.name), call.name, detail)
        self.citations.update(result.get("citations") or [])
        self._evidence.append(json.dumps(result, default=str))
        return result

    def finish(self, text: str, stop_reason: str | None = None) -> Decision:
        """Settles the outcome from facts, then checks the wording against it."""
        text = (text or "").strip()
        problem = None
        if not self.resolved and self._settle(stop_reason):
            problem = "it was written before the case was opened"
        elif text:
            problem = _wording_problem(text, self.outcome, " ".join(self._evidence))
        if text and problem:
            self._add_trace(
                "SupervisorAgent", "response_guardrail",
                f"Replaced the drafted reply: {problem}.",
            )
        if problem or not text:
            text = self._standard_reply()

        return Decision(
            customer_id=self.req.customer_id,
            request_type=self.req.request_type,
            outcome=self.outcome,
            terms=self.terms,
            reasoning=self._unmask(text),
            policy_citations=sorted(self.citations),
            trace=self.trace,
            case_id=self.case_id,
            record_hash=self.record_hash,
            pii_redacted=True,
        )

    def _settle(self, stop_reason: str | None) -> bool:
        """Resolves a run the model left open. Returns True if it escalated."""
        assessed = assess_request(self.req)
        self.citations.update(assessed["evaluation"].get("citations") or [])
        if assessed["status"] == "needs_information":
            self.outcome = "needs_information"
            self.terms = {"missing_information": assessed["missing_information"]}
            return False
        if assessed["status"] == "offer" and not assessed["executable"]:
            self.outcome = "counter_offer"
            self.terms = assessed["offer"]
            self._evidence.append(json.dumps(assessed["offer"]))
            return False

        # Either policy requires a human, or the model stopped before acting
        # on terms it could have executed.
        reasons = [stop_reason] if stop_reason else []
        if assessed["status"] == "offer" and not reasons:
            reasons = ["The agent ended without executing the available in-policy terms."]
        self._record(escalate_request(self.req, reasons))
        self._add_trace(
            "EscalationAgent", "escalate_case",
            "Opened automatically because the agent left the request unresolved.",
        )
        return True

    def _record(self, result: dict):
        status = result.get("status")
        if status == "executed":
            self.outcome = "approved"
            self.terms = result
        elif status == "escalated":
            self.outcome = "escalated"
            self.case_id = result["case_id"]
        else:
            return
        self.record_hash = result.get("record_hash")

    def _add_trace(self, agent: str, action: str, detail: str):
        self.trace.append(TraceStep(agent=agent, action=action, detail=detail))

    def _unmask(self, text: str) -> str:
        # Account IDs are already stored with the case. Other identifiers stay
        # masked because this response is persisted for idempotent replays.
        _, tokens = PIISanitizer.sanitize(self.req.customer_message)
        for token, original in tokens.items():
            text = text.replace(
                token, original if token.startswith("[ACCOUNT_") else "[redacted]"
            )
        return text

    def _standard_reply(self) -> str:
        if self.outcome == "approved":
            return f"Your request is complete: {_describe(self.terms)}."
        if self.outcome == "counter_offer":
            return (
                "I can't offer exactly what you asked for, but I can offer "
                f"{_describe(self.terms)}. Nothing has changed yet. If you'd like "
                "to go ahead, please send a new request for these terms."
            )
        if self.outcome == "needs_information":
            missing = " and ".join(self.terms["missing_information"])
            return f"I need a little more detail before I can help. Please provide {missing}."
        return (
            "Your request needs a decision from one of our specialists, so I've "
            f"passed it on for human review. Your case reference is {self.case_id}. "
            "No changes have been made yet."
        )


def _describe(terms: dict) -> str:
    if "new_rate" in terms or "offered_rate" in terms:
        return f"a loan rate of {terms.get('new_rate', terms.get('offered_rate'))}%"
    if "new_limit" in terms:
        kind = "temporary" if terms.get("is_temporary") else "permanent"
        return f"a {kind} credit limit of {terms['new_limit']:,.2f}"
    if "credit_amount" in terms or "granted_credit" in terms:
        return f"a credit of {terms.get('credit_amount', terms.get('granted_credit')):,.2f}"
    return f"a fee waiver of {terms.get('amount', terms.get('waived_amount')):,.2f}"


_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_CLAIMED_FIGURE = re.compile(
    rf"(?:₹|\$|\brs\.?|\binr)\s*({_NUMBER})"
    rf"|({_NUMBER})\s*(?:%|percent\b|rupees\b|bps\b)",
    re.IGNORECASE,
)
_COMPLETION_CLAIM = re.compile(
    r"\b(?:has been|have been|is now|i've|i have|we've|we have)\s+(?:now\s+|successfully\s+)?"
    r"(?:approved|waived|credited|applied|processed|increased|lowered|reduced)\b",
    re.IGNORECASE,
)

_TIMEFRAME = re.compile(
    r"\b(\d+)[\s-]+((?:business|working)[\s-]+)?(hour|day|week)s?\b", re.IGNORECASE
)


def _timeframes(text: str) -> set[tuple[str, bool, str]]:
    return {(m[1], bool(m[2]), m[3].lower()) for m in _TIMEFRAME.finditer(text)}


def _wording_problem(text: str, outcome: str, evidence: str) -> str | None:
    if outcome != "approved" and _COMPLETION_CLAIM.search(text.replace("’", "'")):
        return "it described an action that has not happened"
    known = {float(n.replace(",", "")) for n in re.findall(_NUMBER, evidence)}
    for match in _CLAIMED_FIGURE.finditer(text):
        figure = float((match[1] or match[2]).replace(",", ""))
        # Basis points in tool results are often quoted as percentages.
        if not any(
            abs(figure - n) < 0.006 or abs(figure - n / 100) < 0.0001 for n in known
        ):
            return f"the figure {match[0].strip()} is not in any tool result"
    if _timeframes(text) - _timeframes(evidence):
        return "it gave a timeframe that is not in any tool result"
    return None
