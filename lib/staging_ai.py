"""Preview only. No prompt, identity or response is recorded here.

Micro-USD. Amounts are conservative ceilings, not provider invoices.
Only models with a reviewed ceiling can run. Hold the whole reservation
on timeout, missing usage or uncertain delivery. SDK retries are disabled.
LIMIT covers the whole rollout, so a hold is sized to its own request: a
flat model ceiling let some thirty lost calls use up the $20.
"""
import json

from lib import config, database, stage_qa

LIMIT = 20_000_000
DB = "kuswise_staging"


class Unavailable(RuntimeError):
    pass


# The API refuses an image over 30,000 patches, and models bill about 1.2 tokens a patch.
IMAGE_TOKENS = 100_000
# Opus at its lowest rate, 6 kbit/s: the longest audio these bytes can hold.
AUDIO_BYTES_PER_MINUTE = 45_000


def chat_bound(request):
    """Ceiling for one chat request. A token is at least one UTF-8 byte."""
    images = 0

    def strip(value):
        nonlocal images
        if isinstance(value, list):
            return [strip(v) for v in value]
        if isinstance(value, dict):
            if value.get("type") == "image_url":
                images += 1
                return {}
            return {k: strip(v) for k, v in value.items()}
        return value

    text = strip([request.get(k) for k in ("messages", "tools", "response_format")])
    tokens = 2000 + len(json.dumps(text, ensure_ascii=False, default=str).encode()) + images * IMAGE_TOKENS
    return (tokens * 40 + int(request["max_completion_tokens"]) * 125 + 99) // 100


def audio_bound(size):
    return (size // AUDIO_BYTES_PER_MINUTE + 1) * 5000


def quote(model, kind):
    # See developers.openai.com/api/docs/models/{gpt-6-luna,gpt-transcribe}.
    # Standard tier. Overestimate cache writes, long context and regional uplift.
    # 1.05M input at $0.40/M and 128K completion at $1.25/M => <= $0.58.
    if kind == "chat" and model == config.QA_CHAT_MODEL:
        return 600_000
    # 2 MiB voice notes, normally <= 90s. Hold over 200 minutes at $0.0045/min.
    if kind == "transcribe" and model == config.QA_VOICE_MODEL:
        return 1_000_000
    raise Unavailable("Unpriced QA model")


def reserve(kind, held):
    # Independent connection: a request rollback cannot undo a paid attempt.
    with database.get_conn() as c:
        c.execute("SET LOCAL statement_timeout='4s'")
        if c.execute("SELECT current_database()").fetchone()[0] != DB:
            raise Unavailable("Unexpected database")
        c.execute("SELECT pg_advisory_xact_lock(274161, 27)")
        spent = c.execute("SELECT coalesce(sum(coalesce(settled,held)),0) FROM qa_ai_calls").fetchone()[0]
        if spent + held > LIMIT:
            raise Unavailable("QA budget exhausted")
        return c.execute("INSERT INTO qa_ai_calls(kind,held) VALUES(%s,%s) RETURNING id",
                         (kind, held)).fetchone()[0]


def cost(kind, response):
    usage = getattr(response, "usage", None)
    if kind == "chat":
        inp = getattr(usage, "prompt_tokens", None)
        out = getattr(usage, "completion_tokens", None)
        if type(inp) is int and inp > 0 and type(out) is int and out >= 0:
            return (inp * 40 + out * 125 + 99) // 100
    else:
        seconds = getattr(usage, "seconds", None) or getattr(response, "duration", None)
        if isinstance(seconds, (int, float)) and 0 < seconds <= 12000:
            return (int(seconds / 60) + 1) * 5000
    return None


def settle(attempt, actual):
    with database.get_conn() as c:
        c.execute("SET LOCAL statement_timeout='4s'")
        # A bill above its hold still counts in full.
        c.execute("UPDATE qa_ai_calls SET held=greatest(held,%s), settled=%s WHERE id=%s AND settled IS NULL",
                  (actual, actual, attempt))


def refused(exc):
    """The provider turned the request down before any work: nothing is billed."""
    status = getattr(exc, "status_code", None)
    return type(status) is int and 400 <= status < 500 and status != 408


def invoke(model, kind, call, bound=None):
    if not stage_qa.active():
        return call()
    if not config.OPENAI_API_KEY or config.OPENAI_MAX_RETRIES != 0:
        raise Unavailable("QA AI is not configured")
    held = quote(model, kind)
    if bound:
        held = min(held, bound())
    attempt = reserve(kind, held)
    try:
        result = call()
    except Exception as exc:
        if refused(exc):
            try:
                settle(attempt, 0)
            except Exception:
                pass  # Keep the hold.
        raise
    try:
        actual = cost(kind, result)
        if actual is not None and actual > 0:
            settle(attempt, actual)
    except Exception:
        # Keep the full hold and return an already paid-for response.
        pass
    return result
