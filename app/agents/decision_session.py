"""The provider-independent agent loop.

The server runs every read-only check up front and hands the model one
briefing, so a request needs one model call, or two when there is an action to
take. Each LLM provider only implements `Conversation`. Everything that affects
the outcome lives here once, so all providers get the same guarantees:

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
from typing import Any, Callable, Protocol

from app import database as db
from app.agents.assessment import ACTION_FOR_REQUEST, FRAUD_REVIEW_REASON, assess_request
from app.agents.supervisor_common import agent_for_tool, customer_request_text
from app.models import Decision, DecisionRequest, RequestType, TraceStep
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


# Given the opening message and whether the model may act, starts a conversation.
StartConversation = Callable[[str, bool], Conversation]

_CHECKS = {
    RequestType.LOAN_RATE_NEGOTIATION: ("check_loan_negotiation_policy", "negotiate_loan_rate"),
    RequestType.FEE_WAIVER: ("check_fee_waiver_policy", "negotiate_fee_waiver"),
    RequestType.CREDIT_LIMIT_INCREASE: ("check_credit_limit_policy", "negotiate_credit_limit"),
    RequestType.RETENTION_OFFER: ("check_retention_offer_policy", "negotiate_retention_offer"),
}


def run_agent(req: DecisionRequest, start: StartConversation, max_turns: int) -> Decision:
    session = DecisionSession(req)
    briefing, can_act = session.prepare()
    conversation = start(briefing, can_act)
    for _ in range(max_turns):
        try:
            text, calls = conversation.next_turn()
        except Exception as e:
            if not session.resolved:
                # Nothing has been written, so the client can safely retry.
                raise RuntimeError("The LLM provider call failed.") from e
            logger.exception("LLM failed after the request was resolved")
            session.add_trace(
                "SupervisorAgent", "provider_fallback",
                "The model was unavailable, so the standard reply was sent.",
            )
            return session.finish("")
        if not calls:
            return session.finish(text)
        conversation.add_results([(call, session.call_tool(call)) for call in calls])
    return session.finish(
        "", stop_reason="The agent reached its turn limit without resolving the request."
    )


def accept_offer(req: DecisionRequest) -> Decision:
    """Executes terms the customer accepted. Needs no model: `req` asks for
    exactly the offered terms, and policy is checked again before acting."""
    session = DecisionSession(req)
    session.add_trace("SupervisorAgent", "accept_offer", "The customer accepted the offer.")
    assessed = assess_request(req)
    if assessed["executable"]:
        session.call_tool(ToolCall("execute_action", {
            "customer_id": req.customer_id,
            "action_type": ACTION_FOR_REQUEST[req.request_type],
            "params": assessed["params"],
        }))
    return session.finish("")


class DecisionSession:
    def __init__(self, req: DecisionRequest):
        self.req = req
        self.trace: list[TraceStep] = []
        self.citations: set[str] = set()
        self.outcome: str | None = None
        self.terms: dict[str, Any] = {}
        self.case_id: str | None = None
        self.extras: list[str] = []  # advice the standard reply must include too
        self.record_hash: str | None = None
        self._evidence = [
            req.model_dump_json(include={"customer_message", "requested_value"})
        ]

    @property
    def resolved(self) -> bool:
        return self.outcome is not None

    def prepare(self) -> tuple[str, bool]:
        """Runs the checks and returns (opening message, whether the model may act)."""
        check, negotiate = _CHECKS[self.req.request_type]
        customer_id = {"customer_id": self.req.customer_id}
        self.call_tool(ToolCall("get_customer_profile", customer_id))
        self.call_tool(ToolCall("review_fraud_risk", {}))
        policy = self.call_tool(ToolCall(check, customer_id))

        assessed = assess_request(self.req)
        status = assessed["status"]
        customer = db.get_customer(self.req.customer_id) or {}
        briefing = {
            "status": status,
            "customer_name": customer.get("full_name"),
        }
        if self.req.request_type != RequestType.LOAN_RATE_NEGOTIATION:
            briefing["currency"] = "INR (₹)"  # next to a rate it gives "9.5% INR"
        if status == "review":
            # Policy leaves no choice here, so don't wait for the model.
            case = self.call_tool(ToolCall("escalate_case", {
                **customer_id, "request_type": self.req.request_type.value, "reasons": [],
            }))
            if "error" in case:
                raise RuntimeError("The review case could not be created.")
            # Only the reasons that apply: given the whole policy, models cite
            # rules this customer didn't break. A fraud flag is for reviewers.
            briefing["reasons"] = [
                "The request needs an additional check by a person."
                if reason == FRAUD_REVIEW_REASON else reason
                for reason in assessed["reasons"]
            ]
            briefing["case_id"] = case["case_id"]
            briefing["review_time"] = case["handoff_packet"]["sla"]
        elif status == "needs_information":
            briefing["missing_information"] = assessed["missing_information"]
        else:
            briefing["policy_context"] = policy.get("policy_context")
            briefing["offer"] = self.call_tool(ToolCall(negotiate, {}))
            briefing["policy_facts"] = {
                k: v for k, v in assessed["evaluation"].items()
                if k not in ("policy_context", "citations", "escalation_reasons",
                             "prevention_tip", "note", "proof_required_above_bps")
            }
        if status != "needs_information":
            for extra in ("prevention_tip", "note"):
                if assessed["evaluation"].get(extra):
                    briefing[extra] = assessed["evaluation"][extra]
                    self.extras.append(briefing[extra])
        text = (
            customer_request_text(self.req)
            + "\n\nServer assessment:\n" + json.dumps(briefing, default=str)
        )
        return text, assessed["executable"]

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
        self.add_trace(agent_for_tool(call.name), call.name, detail)
        self.citations.update(result.get("citations") or [])
        self._evidence.append(json.dumps(result, default=str))
        return result

    def finish(self, text: str, stop_reason: str | None = None) -> Decision:
        """Settles the outcome from facts, then checks the wording against it."""
        text = (text or "").translate(_PLAIN_CHARACTERS).replace("**", "").strip()
        problem = None
        if not self.resolved and self._settle(stop_reason):
            problem = "it was written before the case was opened"
        elif text:
            problem = _wording_problem(text, self.outcome, " ".join(self._evidence))
        if text and problem:
            self.add_trace(
                "SupervisorAgent", "response_guardrail",
                f"Replaced the drafted reply: {problem}.",
            )
        if problem or not text:
            text = " ".join([self._standard_reply(), *self.extras])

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
        self.add_trace(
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

    def add_trace(self, agent: str, action: str, detail: str):
        self.trace.append(TraceStep(agent=agent, action=action, detail=detail))

    def _unmask(self, text: str) -> str:
        # Identifiers other than account IDs stay masked because this
        # response is persisted for idempotent replays.
        _, tokens = PIISanitizer.sanitize(self.req.customer_message)
        return PIISanitizer.restore_accounts(text, tokens)

    def _standard_reply(self) -> str:
        if self.outcome == "approved":
            return f"Your request is complete: {_describe(self.terms)}."
        if self.outcome == "counter_offer":
            return (
                "I can't offer exactly what you asked for, but I can offer "
                f"{_describe(self.terms)}. Nothing has changed yet. Would you "
                "like to accept this offer?"
            )
        if self.outcome == "needs_information":
            missing = " and ".join(self.terms["missing_information"])
            return f"I need a little more detail before I can help. Please tell me {missing}."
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
        text = f"a {kind} credit limit of ₹{terms['new_limit']:,.2f}"
        if terms.get("reverts_on"):
            text += f", until your previous limit returns on {terms['reverts_on']}"
        return text
    if "credit_amount" in terms or "granted_credit" in terms:
        return f"a credit of ₹{terms.get('credit_amount', terms.get('granted_credit')):,.2f}"
    return f"a fee waiver of ₹{terms.get('amount', terms.get('waived_amount')):,.2f}"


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

# Models like typographic hyphens and spaces, which break copied case IDs.
_PLAIN_CHARACTERS = {0x2010: "-", 0x2011: "-", 0x00A0: " ", 0x202F: " "}
_NUMBER_WORDS = {
    word: str(i) for i, word in enumerate(
        "one two three four five six seven eight nine ten".split(), start=1)
}
_TIMEFRAME = re.compile(
    rf"\b(\d+|{'|'.join(_NUMBER_WORDS)})[\s-]+((?:business|working)[\s-]+)?(hour|day|week)s?\b", re.IGNORECASE
)


def _timeframes(text: str) -> set[tuple[str, bool, str]]:
    return {
        (_NUMBER_WORDS.get(m[1].lower(), m[1]), bool(m[2]), m[3].lower())
        for m in _TIMEFRAME.finditer(text)
    }


def _wording_problem(text: str, outcome: str, evidence: str) -> str | None:
    if outcome != "approved" and _COMPLETION_CLAIM.search(text.replace("’", "'")):
        return "it described an action that has not happened"
    if re.search(r"[$€£]\s*\d", text):
        return "it used the wrong currency"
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
