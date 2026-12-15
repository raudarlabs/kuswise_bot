"""Shared OpenAI client + the one place that knows model-specific parameters.

Every OpenAI call in the bot goes through here, so a model retirement is a
config change (env var), not a code change spread over 12 call sites.

Why this exists (2026-12): OpenAI shuts down gpt-4o / gpt-4.1-mini on
2027-01-14 and whisper-1 on 2027-02-26. The replacement, gpt-6-luna, is a
reasoning model:
  * it takes ``max_completion_tokens`` (``max_tokens`` is deprecated), and
    that budget covers hidden reasoning tokens as well as the visible reply;
  * it takes ``reasoning_effort``.

We default to ``reasoning_effort="none"`` — closest to gpt-4o behaviour,
lowest latency (the webhook must finish well inside Telegram's window) and
no reasoning tokens eating the reply budget. When effort is raised via env,
``_completion_budget`` adds headroom so a reasoning model doesn't spend the
whole budget thinking and return an empty reply.

Rollback: set ``OPENAI_MODEL_*=gpt-4o`` and ``OPENAI_REASONING_EFFORT=``
(empty) — ``reasoning_effort`` is then not sent, which older models require.
Only possible until the old models shut down.
"""
from __future__ import annotations

from openai import OpenAI

from lib import hooks
from lib.config import (
    OPENAI_API_KEY,
    OPENAI_MAX_RETRIES,
    OPENAI_REASONING_EFFORT,
    OPENAI_REASONING_HEADROOM_TOKENS,
    OPENAI_TIMEOUT_S,
)


_client: OpenAI | None = None


def get_client() -> OpenAI:
    """Lazily-built shared client.

    Timeout: Telegram's webhook window is ~60 s (scar 5.3), the SDK default
    is 600 s. ``max_retries`` is explicit because the SDK default (2) turns a
    45 s timeout into ~2.5 minutes of waiting.
    """
    global _client
    if _client is None:
        _client = OpenAI(
            api_key=OPENAI_API_KEY,
            timeout=OPENAI_TIMEOUT_S,
            max_retries=OPENAI_MAX_RETRIES,
        )
    return _client


def _completion_budget(visible_tokens: int) -> int:
    """``max_completion_tokens`` for a reply of up to ``visible_tokens``.

    The limit counts reasoning tokens too, so with any effort other than
    ``none`` we reserve extra room for them.
    """
    if OPENAI_REASONING_EFFORT and OPENAI_REASONING_EFFORT != "none":
        return visible_tokens + OPENAI_REASONING_HEADROOM_TOKENS
    return visible_tokens


def guard(model: str, kind: str) -> None:
    """Run the ``openai.before_call`` hooks (e.g. the global spend cap from
    workstream C). A hook raises to block the call. ``kind`` is ``chat`` or
    ``transcribe``."""
    hooks.run_guards("openai.before_call", model=model, kind=kind)


def chat_completion(
    *,
    model: str,
    messages: list[dict],
    max_output_tokens: int,
    response_format: dict | None = None,
) -> str:
    """Run one Chat Completions call and return the reply text ('' if none).

    ``max_output_tokens`` is the budget for the *visible* reply — the same
    number call sites used to pass as ``max_tokens``.
    """
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": _completion_budget(max_output_tokens),
    }
    if OPENAI_REASONING_EFFORT:
        kwargs["reasoning_effort"] = OPENAI_REASONING_EFFORT
    if response_format is not None:
        kwargs["response_format"] = response_format
    guard(model, "chat")
    resp = get_client().chat.completions.create(**kwargs)
    return resp.choices[0].message.content or ""
