from typing import Any, Optional

import pytest

from agent.engine import AgentEngine, OutputLimitError
from llm import Llm
from agent.providers.base import ProviderTurn
from agent.tools import ToolCall


def _engine() -> AgentEngine:
    async def send_message(
        message_type: str,
        value: Optional[str],
        variant_index: int,
        data: Optional[dict[str, Any]],
        event_id: Optional[str],
    ) -> None:
        return None

    return AgentEngine(
        send_message=send_message,
        variant_index=0,
        openai_api_key="key",
        openai_base_url=None,
        anthropic_api_key=None,
        gemini_api_key=None,
        replicate_api_key=None,
        should_generate_images=False,
        recorder=None,
    )


class _TruncatedSession:
    """A session whose first turn stopped at the provider's output cap."""

    def __init__(self, turn: ProviderTurn) -> None:
        self._turn = turn
        self.appended: list[Any] = []
        self.closed = False
        self.turns = 0

    async def stream_turn(self, on_event: Any) -> ProviderTurn:
        self.turns += 1
        return self._turn

    async def append_tool_results(
        self, turn: ProviderTurn, executed_tool_calls: list[Any]
    ) -> None:
        self.appended.append(turn)

    def total_cost_usd(self) -> Optional[float]:
        return None

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_truncated_tool_call_is_not_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A create_file cut off mid-page arrives as valid but short JSON. Running
    # it would save half a page and report success.
    session = _TruncatedSession(
        ProviderTurn(
            assistant_text="",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="create_file",
                    arguments={
                        "path": "index.html",
                        "content": "<html><body><h1>half a pa",
                    },
                )
            ],
            truncated=True,
        )
    )
    monkeypatch.setattr("agent.engine.create_provider_session", lambda **kwargs: session)

    engine = _engine()
    with pytest.raises(OutputLimitError):
        await engine.run(Llm.GPT_5_5_HIGH, [])

    assert engine.file_state.content == ""
    assert session.appended == []
    assert session.closed is True


@pytest.mark.asyncio
async def test_truncated_final_answer_is_not_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Gemini returns a cut-off answer with no tool call; returning it would
    # present a partial page as a finished one.
    session = _TruncatedSession(
        ProviderTurn(
            assistant_text="<html><body><h1>half a pa",
            tool_calls=[],
            truncated=True,
        )
    )
    monkeypatch.setattr("agent.engine.create_provider_session", lambda **kwargs: session)

    engine = _engine()
    with pytest.raises(OutputLimitError):
        await engine.run(Llm.GPT_5_5_HIGH, [])

    assert engine.file_state.content == ""
    assert session.closed is True


def test_output_limit_message_is_safe_for_users() -> None:
    # The message is shown verbatim in variantError, so it must read as a
    # human instruction and must not leak internal limits or cost.
    message = str(OutputLimitError())
    assert message
    assert "$" not in message


# --- provider stop signals -------------------------------------------------


class _FakeAnthropicStream:
    def __init__(self, message: Any) -> None:
        self._message = message

    async def __aenter__(self) -> "_FakeAnthropicStream":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def __aiter__(self) -> "_FakeAnthropicStream":
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration

    async def get_final_message(self) -> Any:
        return self._message


def _anthropic_session(message: Any) -> Any:
    from types import SimpleNamespace

    from agent.providers.anthropic.provider import AnthropicProviderSession

    client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kwargs: _FakeAnthropicStream(message)))
    return AnthropicProviderSession(
        client=client,  # type: ignore[arg-type]
        model=Llm.CLAUDE_OPUS_4_8_HIGH,
        prompt_messages=[{"role": "user", "content": "build it"}],
        tools=[],
    )


@pytest.mark.asyncio
async def test_anthropic_max_tokens_marks_turn_truncated() -> None:
    from types import SimpleNamespace

    message = SimpleNamespace(
        stop_reason="max_tokens",
        content=[SimpleNamespace(type="tool_use", id="t1", name="create_file", input={})],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    turn = await _anthropic_session(message).stream_turn(lambda e: None)  # type: ignore[arg-type]
    assert turn.truncated is True


@pytest.mark.asyncio
async def test_anthropic_normal_stop_is_not_truncated() -> None:
    from types import SimpleNamespace

    message = SimpleNamespace(stop_reason="tool_use", content=[], usage=None)
    turn = await _anthropic_session(message).stream_turn(lambda e: None)  # type: ignore[arg-type]
    assert turn.truncated is False


@pytest.mark.asyncio
async def test_openai_incomplete_counts_usage_and_marks_truncated() -> None:
    from agent.providers.openai import OpenAIResponsesParseState, parse_event

    async def sink(event: Any) -> None:
        return None

    state = OpenAIResponsesParseState()
    await parse_event(
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            },
        },
        state,
        sink,
    )

    assert state.truncated is True
    assert state.turn_usage is not None
    assert state.turn_usage.output == 50

    from agent.providers.openai import _build_provider_turn

    assert _build_provider_turn(state).truncated is True


@pytest.mark.asyncio
async def test_gemini_max_tokens_marks_chunk_truncated() -> None:
    from google.genai import types

    from agent.providers.gemini import GeminiParseState, _parse_chunk

    async def sink(event: Any) -> None:
        return None

    chunk = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text="half a pa")]),
                finish_reason=types.FinishReason.MAX_TOKENS,
            )
        ]
    )
    state = GeminiParseState()
    await _parse_chunk(chunk, state, sink)

    assert state.truncated is True
    assert state.assistant_text == "half a pa"
