"""The Supervisor agent, backed by Gemini via the current `google-genai` SDK
(NOT the deprecated `google-generativeai` package).

Manual (non-automatic) function calling is used deliberately: automatic
function calling in this SDK expects plain Python callables with type-hinted
signatures, which doesn't fit our tool functions (they take a single dict
built from the agent-layer results). Driving the loop by hand also keeps
the shared agent loop in `decision_session` in charge of every tool call.
"""
import json

from google import genai
from google.genai import types

from app.agents.decision_session import ToolCall, run_agent
from app.agents.supervisor_common import (
    LLM_TIMEOUT_SECONDS,
    SYSTEM_PROMPT,
    customer_request_text,
)
from app.config import GEMINI_API_KEY, GEMINI_MODEL, GEMINI_USE_VERTEX_EXPRESS
from app.models import Decision, DecisionRequest
from app.tools import GEMINI_TOOLS, tools_for_request


def _build_tool(req: DecisionRequest) -> types.Tool:
    declarations = [
        types.FunctionDeclaration(
            name=t["name"],
            description=t["description"],
            parameters=t["input_schema"],
        )
        for t in tools_for_request(GEMINI_TOOLS, req)
    ]
    return types.Tool(function_declarations=declarations)


def _json_safe(obj):
    """Round-trips through json.dumps(default=str) so datetimes etc. don't
    break the function_response payload, which must be a plain dict."""
    return json.loads(json.dumps(obj, default=str))


class _Conversation:
    def __init__(self, client, req: DecisionRequest):
        self.client = client
        self.config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[_build_tool(req)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        self.contents: list[types.Content] = [
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=customer_request_text(req))],
            )
        ]

    def next_turn(self):
        response = self.client.models.generate_content(
            model=GEMINI_MODEL, contents=self.contents, config=self.config,
        )
        # A blocked or empty response has no candidate content.
        content = response.candidates[0].content if response.candidates else None
        parts = (content.parts if content else None) or []
        if parts:
            # The model's turn must precede our function_response parts.
            self.contents.append(content)
        text = "".join(p.text for p in parts if p.text and not p.thought)
        calls = [
            ToolCall(p.function_call.name, _json_safe(dict(p.function_call.args or {})))
            for p in parts if p.function_call
        ]
        return text, calls

    def add_results(self, results):
        self.contents.append(types.Content(role="user", parts=[
            types.Part.from_function_response(
                name=call.name, response={"result": _json_safe(result)},
            )
            for call, result in results
        ]))


def handle_request(req: DecisionRequest, max_turns: int = 8) -> Decision:
    if not GEMINI_API_KEY:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Get a free key at "
            "https://aistudio.google.com/apikey and add it to .env."
        )
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        vertexai=GEMINI_USE_VERTEX_EXPRESS,
        http_options=types.HttpOptions(timeout=LLM_TIMEOUT_SECONDS * 1000),
    )
    return run_agent(req, _Conversation(client, req), max_turns)
