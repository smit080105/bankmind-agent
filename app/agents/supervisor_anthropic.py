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
)
from app.config import ANTHROPIC_API_KEY, ANTHROPIC_MODEL
from app.models import Decision, DecisionRequest
from app.tools import TOOLS, action_tools


class _Conversation:
    def __init__(self, client, briefing: str, can_act: bool):
        self.client = client
        self.tool_args = {"tools": action_tools(TOOLS)} if can_act else {}
        self.messages = [{"role": "user", "content": briefing}]

    def next_turn(self):
        response = self.client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1500,
            system=SYSTEM_PROMPT,
            messages=self.messages,
            **self.tool_args,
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


def handle_request(req: DecisionRequest, max_turns: int = 5) -> Decision:
    if not ANTHROPIC_API_KEY:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Add it to .env, or set "
            "LLM_PROVIDER=groq to use the free tier instead."
        )
    client = Anthropic(api_key=ANTHROPIC_API_KEY, timeout=LLM_TIMEOUT_SECONDS)
    return run_agent(
        req, lambda briefing, can_act: _Conversation(client, briefing, can_act), max_turns
    )
