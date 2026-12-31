"""The Supervisor agent, backed by Groq.

Groq's API is OpenAI-compatible: tool calls come back as
`message.tool_calls`, each with a `.function.arguments` string that must be
JSON-decoded (unlike Anthropic, which hands back an already-parsed dict).
The agent loop itself is in `decision_session`.
"""
import json

from groq import BadRequestError, Groq

from app.agents.decision_session import ToolCall, run_agent
from app.agents.supervisor_common import (
    LLM_TIMEOUT_SECONDS,
    SYSTEM_PROMPT,
    customer_request_text,
)
from app.config import GROQ_API_KEY, GROQ_MODEL
from app.models import Decision, DecisionRequest
from app.tools import GROQ_TOOLS, tools_for_request


class _Conversation:
    def __init__(self, client, req: DecisionRequest):
        self.client = client
        self.tools = tools_for_request(GROQ_TOOLS, req)
        self.messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": customer_request_text(req)},
        ]

    def _create(self):
        return self.client.chat.completions.create(
            model=GROQ_MODEL,
            max_tokens=1500,
            temperature=0.2,
            messages=self.messages,
            tools=self.tools,
            tool_choice="auto",
        )

    def next_turn(self):
        try:
            response = self._create()
        except BadRequestError as e:
            # Groq rejects a malformed generated tool call with a 400, which
            # the SDK doesn't retry. Sampling again usually fixes it.
            if "tool_use_failed" not in str(e):
                raise
            response = self._create()
        message = response.choices[0].message
        # The assistant turn, including its tool_calls, must precede results.
        self.messages.append(message.model_dump(exclude_unset=True))
        return message.content or "", [_parse(c) for c in message.tool_calls or []]

    def add_results(self, results):
        for call, result in results:
            self.messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result, default=str),
            })


def _parse(tool_call) -> ToolCall:
    name = tool_call.function.name
    try:
        arguments = json.loads(tool_call.function.arguments or "{}") or {}
    except json.JSONDecodeError as e:
        return ToolCall(name, {}, tool_call.id, f"Malformed tool arguments JSON: {e}")
    if not isinstance(arguments, dict):
        return ToolCall(name, {}, tool_call.id, "Tool arguments must be a JSON object.")
    return ToolCall(name, arguments, tool_call.id)


def handle_request(req: DecisionRequest, max_turns: int = 8) -> Decision:
    if not GROQ_API_KEY:
        raise RuntimeError(
            "GROQ_API_KEY is not set. Get a free key (no card required) at "
            "https://console.groq.com/keys and add it to .env."
        )
    client = Groq(api_key=GROQ_API_KEY, timeout=LLM_TIMEOUT_SECONDS)
    return run_agent(req, _Conversation(client, req), max_turns)
