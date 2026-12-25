"""One structured-output request to Claude, shared by every caller in the bot.

Three places ask Claude for JSON: the genre tag mapping, the per-event genre
classifier and the @mention request parser. They differ only in prompt and
schema, so the rules for reading an answer live here once.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# A request the model declines is run again on this model inside the same API
# call. The API fixes which pairs are allowed, so a model that is not listed
# here is sent without a fallback instead of being rejected for a bad pair.
_REFUSAL_FALLBACKS = {"claude-sonnet-5-6": "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-06-01"

# Claude Sonnet 5.6 picks "medium" when nothing is sent, where earlier Sonnets
# picked "high". Saying it outright keeps the behaviour from moving with the
# model's default.
_EFFORT = "medium"


async def request_json(
    client: Any,
    *,
    model: str,
    purpose: str,
    max_tokens: int,
    system: str,
    prompt: str,
    schema: dict[str, Any],
) -> str | None:
    """Ask for JSON that fits ``schema``; the JSON text, or None when unusable.

    The model always thinks before it answers and that thinking counts toward
    ``max_tokens``, so callers pass a limit well above the JSON they expect.

    Only a response that ends normally is read. Since Claude Sonnet 5.6 a
    response can also end with ``schema_enforcement_failed``: the output never
    fitted the schema, and whatever it holds may be cut short. Sending the
    same request once more usually succeeds, so that is tried once. API
    errors are raised to the caller, which knows what a failure costs it.
    """
    request: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": {
            "effort": _EFFORT,
            "format": {"type": "json_schema", "schema": schema},
        },
    }
    fallback = _REFUSAL_FALLBACKS.get(model)
    response: Any = None
    for attempt in (1, 2):
        if fallback:
            response = await client.beta.messages.create(
                **request, betas=[_FALLBACK_BETA], fallbacks=[{"model": fallback}]
            )
        else:
            response = await client.messages.create(**request)
        if response.stop_reason != "schema_enforcement_failed":
            break
        logger.warning("%s: the answer did not fit the schema (attempt %d)", purpose, attempt)
    if response.stop_reason != "end_turn":
        logger.warning("%s stopped early (%s); ignoring the answer", purpose, response.stop_reason)
        return None
    # Thinking blocks come first and carry no answer; the JSON is the last text.
    texts = [block.text for block in response.content if block.type == "text"]
    if not texts:
        logger.warning("%s returned no text", purpose)
        return None
    return str(texts[-1])
