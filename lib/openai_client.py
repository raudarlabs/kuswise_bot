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
    from lib import stage_qa
    if stage_qa.active():
        raise RuntimeError("External AI disabled on staging")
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
    from lib import stage_qa
    if stage_qa.active():
        import json
        if response_format or "json" in str(messages)[:8000].lower():
            return json.dumps({
                "is_food": True, "meal_name": "QA sample soup", "description": "QA sample soup",
                "nutrition": {"calories": 240, "protein_g": 10, "carbs_g": 32, "fat_g": 8,
                              "fiber_g": 5, "sugar_g": 3},
                "ingredients": [{"name": "QA sample soup", "estimated_grams": 300, "estimated_calories": 240}],
                "confidence": "medium", "health_notes": "", "meal_type": "lunch",
                "items": [], "facts": [], "route": "meal", "kind": "meal",
            })
        return "QA sample. External AI disabled."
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


# ---------- Tool calling (stream H: /ask over the user's own history) ----------

# The loop has to fit the webhook (CLAUDE.md §2): the 200 goes to Telegram
# before processing, but the user is waiting on "Thinking…" and the Vercel
# function has a hard limit. One question = at most ``max_steps`` model
# requests inside ``deadline_s`` wall-clock seconds.
TOOL_LOOP_MAX_STEPS = 4
TOOL_LOOP_DEADLINE_S = 50.0
# One tool result shipped back to the model, in characters (≈ 1.5k tokens).
TOOL_RESULT_MAX_CHARS = 6000
# A request is not started with less time left than this.
_MIN_REQUEST_S = 5.0
# With less time left than this, the request must produce the answer (a tool
# step would need one more request after it).
_FORCE_ANSWER_BELOW_S = 25.0


class ToolLoopResult:
    """Outcome of ``chat_with_tools``.

    ``text``        final reply ('' if the model gave none);
    ``steps``       model requests made;
    ``tool_calls``  [(name, args dict)] in the order they ran;
    ``usage``       summed ``prompt_tokens`` / ``completion_tokens``;
    ``stopped``     ``answer`` | ``max_steps`` | ``deadline``.
    """

    __slots__ = ("text", "steps", "tool_calls", "usage", "stopped")

    def __init__(self) -> None:
        self.text = ""
        self.steps = 0
        self.tool_calls: list[tuple[str, dict]] = []
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0}
        self.stopped = "answer"


def _add_usage(result: ToolLoopResult, resp) -> None:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return
    for key in ("prompt_tokens", "completion_tokens"):
        try:
            result.usage[key] += int(getattr(usage, key, 0) or 0)
        except (TypeError, ValueError):
            pass


def _tool_message(call_id: str, payload) -> dict:
    import json

    if isinstance(payload, str):
        content = payload
    else:
        content = json.dumps(payload, ensure_ascii=False, default=str)
    if len(content) > TOOL_RESULT_MAX_CHARS:
        content = content[: TOOL_RESULT_MAX_CHARS - 20] + "…[truncated]"
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def chat_with_tools(
    *,
    model: str,
    messages: list[dict],
    tools: list[dict],
    run_tool,
    max_output_tokens: int,
    max_steps: int = TOOL_LOOP_MAX_STEPS,
    deadline_s: float = TOOL_LOOP_DEADLINE_S,
    clock=None,
) -> ToolLoopResult:
    """Chat Completions with function calling, run to a final answer.

    ``tools`` are OpenAI tool specs (``{"type": "function", "function":
    {...}}``). ``run_tool(name, args) -> dict | str`` executes one call; it
    is the caller's job to scope it to the user (the model never writes SQL
    and never chooses whose data it reads). An exception inside ``run_tool``
    is returned to the model as ``{"error": ...}`` instead of aborting.

    Every request in the loop goes through ``guard`` (spend cap). The last
    allowed step, and any step started close to the deadline, is sent with
    ``tool_choice="none"`` so the model has to answer with what it already
    has. Each request's timeout is the smaller of ``OPENAI_TIMEOUT_S`` and
    the time left. ``messages`` is not modified.
    """
    import json
    import time

    now = clock or time.monotonic
    started = now()
    result = ToolLoopResult()
    convo = list(messages)
    max_steps = max(1, int(max_steps))

    while result.steps < max_steps:
        left = deadline_s - (now() - started)
        if left < _MIN_REQUEST_S:
            result.stopped = "deadline"
            break
        last = result.steps == max_steps - 1 or left < _FORCE_ANSWER_BELOW_S
        kwargs: dict = {
            "model": model,
            "messages": convo,
            "max_completion_tokens": _completion_budget(max_output_tokens),
            "tools": tools,
            "tool_choice": "none" if last else "auto",
            "timeout": min(float(OPENAI_TIMEOUT_S), left),
        }
        if OPENAI_REASONING_EFFORT:
            kwargs["reasoning_effort"] = OPENAI_REASONING_EFFORT
        guard(model, "chat")
        resp = get_client().chat.completions.create(**kwargs)
        result.steps += 1
        _add_usage(result, resp)
        msg = resp.choices[0].message
        calls = list(getattr(msg, "tool_calls", None) or [])
        if not calls:
            result.text = (msg.content or "").strip()
            result.stopped = "answer"
            return result

        convo.append({
            "role": "assistant",
            "content": msg.content or None,
            "tool_calls": [
                {"id": c.id, "type": "function",
                 "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                for c in calls
            ],
        })
        for c in calls:
            name = c.function.name
            try:
                args = json.loads(c.function.arguments or "{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments must be an object")
            except ValueError as exc:
                result.tool_calls.append((name, {}))
                convo.append(_tool_message(c.id, {"error": f"bad arguments: {exc}"}))
                continue
            result.tool_calls.append((name, args))
            try:
                payload = run_tool(name, args)
            except Exception as exc:  # tool errors go back to the model
                payload = {"error": type(exc).__name__}
            convo.append(_tool_message(c.id, payload))

    if result.steps >= max_steps:
        result.stopped = "max_steps"
    return result
