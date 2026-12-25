from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from music_event_bot.claude_json import request_json

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}


def _text(value: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=value)


def _response(stop_reason: str, *blocks: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks))


class FakeClient:
    """Records which endpoint each request went to, and answers in order."""

    def __init__(self, *responses: SimpleNamespace) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.messages = SimpleNamespace(create=self._endpoint("messages"))
        self.beta = SimpleNamespace(
            messages=SimpleNamespace(create=self._endpoint("beta.messages"))
        )

    def _endpoint(self, name: str) -> Any:
        async def create(**kwargs: Any) -> SimpleNamespace:
            self.calls.append((name, kwargs))
            return self._responses.pop(0)

        return create


async def _ask(client: FakeClient, model: str = "claude-sonnet-5-6") -> str | None:
    return await request_json(
        client,
        model=model,
        purpose="Test request",
        max_tokens=4000,
        system="system text",
        prompt="prompt text",
        schema=SCHEMA,
    )


async def test_sonnet_5_6_is_sent_with_a_refusal_fallback_and_an_effort() -> None:
    client = FakeClient(_response("end_turn", _text(json.dumps({"ok": True}))))

    assert await _ask(client) == json.dumps({"ok": True})

    endpoint, request = client.calls[0]
    assert endpoint == "beta.messages"
    assert request["fallbacks"] == [{"model": "claude-sonnet-5-5"}]
    assert request["betas"] == ["server-side-fallback-2026-06-01"]
    assert request["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": SCHEMA},
    }
    assert request["messages"] == [{"role": "user", "content": "prompt text"}]
    assert (request["system"], request["max_tokens"]) == ("system text", 4000)


async def test_a_model_without_a_listed_fallback_uses_the_plain_endpoint() -> None:
    client = FakeClient(_response("end_turn", _text("{}")))

    assert await _ask(client, model="claude-haiku-5-5") == "{}"

    endpoint, request = client.calls[0]
    assert endpoint == "messages"
    assert "fallbacks" not in request and "betas" not in request
    assert request["model"] == "claude-haiku-5-5"


async def test_the_answer_is_the_last_text_after_any_thinking() -> None:
    thinking = SimpleNamespace(type="thinking", thinking="")
    fallback = SimpleNamespace(type="fallback")
    client = FakeClient(
        _response("end_turn", thinking, _text("draft"), fallback, _text('{"ok": true}'))
    )
    assert await _ask(client) == '{"ok": true}'


async def test_an_answer_that_missed_the_schema_is_asked_for_once_more() -> None:
    client = FakeClient(
        _response("schema_enforcement_failed", _text('{"ok": tr')),
        _response("end_turn", _text('{"ok": true}')),
    )
    assert await _ask(client) == '{"ok": true}'
    assert len(client.calls) == 2
    assert client.calls[0][1] == client.calls[1][1]


async def test_a_second_schema_miss_is_given_up_on_and_never_parsed() -> None:
    client = FakeClient(
        _response("schema_enforcement_failed", _text('{"ok": tr')),
        _response("schema_enforcement_failed"),
    )
    assert await _ask(client) is None
    assert len(client.calls) == 2


async def test_refused_cut_off_and_empty_answers_are_dropped_without_a_retry() -> None:
    for response in (
        _response("refusal"),
        _response("max_tokens", _text('{"ok": tr')),
        _response("end_turn", SimpleNamespace(type="thinking", thinking="")),
    ):
        client = FakeClient(response)
        assert await _ask(client) is None
        assert len(client.calls) == 1
