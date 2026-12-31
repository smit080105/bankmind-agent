"""The Supervisor agent, backed by Claude (Anthropic tool-use).

Only the provider-specific message format lives here; the agent loop is in
`decision_session`.
"""
import json

from anthropic import Anthropic

from app.agents.decision_session import ToolCall, run_agent
from app.agents.supervisor_common import (
    LLM_TIMEOUT_SECONDS,
    SYSTEM_PROMPT,
    customer_request_text,
)
from app.config import ANTHROPIC_API_KEY, ANTHROPIC_MODEL
from app.models import Decision, DecisionRequest
from app.tools import TOOLS, tools_for_request


class _Conversation:
    def __init__(self, client, req: DecisionRequest):
        self.client = client
        self.tools = tools_for_request(TOOLS, req)
        self.messages = [{"role": "user", "content": customer_request_text(req)}]

    def next_turn(self):
        response = self.client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1500,
            system=SYSTEM_PROMPT,
            tools=self.tools,
            messages=self.messages,
        )
        self.messages.append({"role": "assistant", "content": response.content})
        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [
            ToolCall(b.name, b.input, b.id)
            for b in response.content if b.type == "tool_use"
        ]
        return text, calls

    def add_results(self, results):
        self.messages.append({"role": "user", "content": [
            {
                "type": "tool_result",
                "tool_use_id": call.id,
                "content": json.dumps(result, default=str),
                "is_error": "error" in result,
            }
            for call, result in results
        ]})


def handle_request(req: DecisionRequest, max_turns: int = 8) -> Decision:
    if not ANTHROPIC_API_KEY:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Add it to .env, or set "
            "LLM_PROVIDER=groq to use the free tier instead."
        )
    client = Anthropic(api_key=ANTHROPIC_API_KEY, timeout=LLM_TIMEOUT_SECONDS)
    return run_agent(req, _Conversation(client, req), max_turns)
