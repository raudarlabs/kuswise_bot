"""Delayed jobs: "send this user X at time T", accurate to a few minutes.

First user: the wellbeing question 15 min / 1 h / 2 h after a meal (N3,
stream F). The hourly crons are too coarse for that and Vercel drops 30–40 %
of their fires (CLAUDE.md scar 5.7).

Usage (provider side, e.g. ``lib/wellbeing.py``)::

    from lib import scheduler

    @scheduler.handler("wellbeing.ask")
    def _ask(conn, job):                  # job.user_id, job.payload, job.due_at
        ...send the question...

    scheduler.schedule(conn, "wellbeing.ask", user_id, timedelta(hours=1),
                       {"meal_ids": [12]}, dedupe_key=f"wb:{user_id}",
                       expires_at=now + timedelta(hours=3))

Design
======

**Source of truth: the ``scheduled_jobs`` table** (migration 120). A job is
``pending`` → ``running`` → ``done``; or ``failed`` (handler kept raising),
``expired`` (``expires_at`` passed before it ran), ``cancelled``, ``lost``
(see below). The dispatcher claims due jobs with
``UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED)`` and commits the
claim *before* calling the handler, so two overlapping dispatchers (a cron
fire, a QStash delivery, a duplicate delivery — all of which happen) never
run the same job twice.

**Wake-up: Upstash QStash, one delayed HTTP call per job, plus an hourly
sweep.** Options considered:

* *Vercel cron every 5 minutes.* Allowed on Pro (Hobby is limited to one
  run a day and would fail the deploy — the existing hourly crons prove the
  project is on Pro). But each run has to ask Postgres whether anything is
  due, and Neon suspends compute only after ~5 idle minutes: a 5-minute poll
  keeps the free-plan database awake 24/7 (~730 compute-hours a month),
  which is why the hourly crons were already moved to share one wake-up at
  :00. It is also still a cron: "best effort", fires get dropped, so up to
  10+ minutes late. Vercel also marks Cron Jobs as legacy (moving to
  "Schedules").
* *Delayed queue (QStash).* ``schedule()`` publishes a message with
  ``Upstash-Not-Before = due_at``; QStash POSTs ``/api/cron_scheduler`` at
  that moment and retries until it gets a 2xx. Precision: seconds. Postgres
  is touched only when something is actually due. Free plan: 1,000
  messages/day, 7-day max delay — one message per job is plenty for the
  wellbeing question (≤ 3 per user per day). Delivery is at-least-once, so
  duplicates are expected and harmless (claiming is atomic; each message
  also carries ``Upstash-Deduplication-Id``).

Chosen: **table + QStash + hourly sweep.** The hourly sweep
(``GET /api/cron_scheduler``, ``0 * * * *``, same minute as the other crons,
so Neon still wakes once an hour) runs whatever is overdue: jobs whose
QStash message was lost, jobs scheduled while QStash was not configured or
unreachable, jobs released by a time budget. So jobs *catch up* instead of
being lost. Without ``QSTASH_TOKEN`` the scheduler still works, at
hourly precision (fine for a dev bot, not for the 15-minute question).

**Exactly-once toward the user.** A job is claimed once; the handler runs
at most once per attempt. Handlers must raise only *before* any
user-visible side effect (raise :class:`Retry` to try again later; any
other exception also retries, up to ``max_attempts``). A job stuck in
``running`` (the function was killed mid-handler) is marked ``lost`` after
15 minutes and **not** retried: we cannot know whether the message went
out, and a missing wellbeing question is better than a duplicate one. The
health monitor reports ``lost`` and ``failed`` counts.

**Handlers by ``kind``.** ``kind`` is ``"<module>.<name>"``. The dispatcher
looks it up in the registry; if the kind is unknown it imports
``lib.<module>`` once (so ``wellbeing.ask`` loads ``lib/wellbeing.py``,
which registers itself at import) — a new stream adds jobs without editing
this file. A kind with no handler is marked ``failed``.

Environment
===========

``QSTASH_TOKEN``                 enables QStash wake-ups (else hourly only)
``QSTASH_URL``                   API base, default ``https://qstash.upstash.io``
``QSTASH_CURRENT_SIGNING_KEY``,
``QSTASH_NEXT_SIGNING_KEY``      verify the ``Upstash-Signature`` of wake-ups
``SCHEDULER_WAKE_URL``           full URL QStash should call; default
                                 ``https://$VERCEL_PROJECT_PRODUCTION_URL/api/cron_scheduler``
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

STALE_RUNNING_AFTER = timedelta(minutes=15)
RETRY_DELAY = timedelta(minutes=5)
PRUNE_AFTER_DAYS = 30
WAKE_GRACE = timedelta(seconds=60)   # QStash vs. DB clock skew
DEFAULT_BATCH = 20

_KIND_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z0-9_.]+$")


class Retry(Exception):
    """Raise from a handler (before any side effect) to run it again later."""

    def __init__(self, delay: timedelta | float = RETRY_DELAY, reason: str = ""):
        super().__init__(reason or "retry")
        self.delay = delay if isinstance(delay, timedelta) else timedelta(seconds=float(delay))


@dataclass
class Job:
    id: int
    kind: str
    user_id: Optional[int]
    due_at: datetime
    payload: dict = field(default_factory=dict)
    attempts: int = 1
    max_attempts: int = 3
    dedupe_key: Optional[str] = None
    expires_at: Optional[datetime] = None


Handler = Callable[[Any, Job], None]
_handlers: dict[str, Handler] = {}
_autoload_tried: set[str] = set()


# ---------- registration ----------

def register(kind: str, fn: Handler) -> Handler:
    if not _KIND_RE.match(kind or ""):
        raise ValueError(f"bad job kind {kind!r}: use '<module>.<name>', lowercase")
    existing = _handlers.get(kind)
    if existing is not None and existing is not fn:
        raise ValueError(f"job kind {kind!r} already has a handler")
    _handlers[kind] = fn
    return fn


def handler(kind: str) -> Callable[[Handler], Handler]:
    """Decorator form of :func:`register`."""
    def deco(fn: Handler) -> Handler:
        return register(kind, fn)
    return deco


def get_handler(kind: str) -> Optional[Handler]:
    fn = _handlers.get(kind)
    if fn is not None or not _KIND_RE.match(kind or ""):
        return fn
    module = kind.split(".", 1)[0]
    if module not in _autoload_tried:
        _autoload_tried.add(module)
        try:
            importlib.import_module(f"lib.{module}")
        except ModuleNotFoundError:
            pass
        except Exception as exc:
            _log("scheduler_autoload_failed", exc=exc, module=module)
    return _handlers.get(kind)


def _reset_for_tests() -> None:
    _handlers.clear()
    _autoload_tried.clear()


# ---------- SQL ----------

_SQL_INSERT = """
    INSERT INTO scheduled_jobs (kind, user_id, due_at, expires_at, payload,
                                dedupe_key, max_attempts)
    VALUES (%(kind)s, %(user_id)s, %(due_at)s, %(expires_at)s, %(payload)s,
            %(dedupe_key)s, %(max_attempts)s)
    ON CONFLICT (kind, dedupe_key) WHERE status = 'pending' AND dedupe_key IS NOT NULL
    DO UPDATE SET due_at = EXCLUDED.due_at,
                  expires_at = EXCLUDED.expires_at,
                  payload = EXCLUDED.payload,
                  user_id = EXCLUDED.user_id,
                  max_attempts = EXCLUDED.max_attempts
    RETURNING id
"""

_SQL_CANCEL = """
    UPDATE scheduled_jobs
    SET status = 'cancelled', finished_at = NOW()
    WHERE status = 'pending' AND kind = %(kind)s
      AND (%(user_id)s::bigint IS NULL OR user_id = %(user_id)s::bigint)
      AND (%(dedupe_key)s::text IS NULL OR dedupe_key = %(dedupe_key)s::text)
"""

_SQL_PENDING = """
    SELECT id, kind, user_id, due_at, payload, attempts, max_attempts,
           dedupe_key, expires_at
    FROM scheduled_jobs
    WHERE status = 'pending' AND user_id = %(user_id)s
      AND (%(kind)s::text IS NULL OR kind = %(kind)s::text)
    ORDER BY due_at
"""

_SQL_MARK_LOST = """
    UPDATE scheduled_jobs
    SET status = 'lost', finished_at = NOW(),
        last_error = 'still running after ' || %(stale_min)s::text || ' min; not retried'
    WHERE status = 'running'
      AND started_at < NOW() - make_interval(mins => %(stale_min)s::int)
"""

_SQL_EXPIRE = """
    UPDATE scheduled_jobs
    SET status = 'expired', finished_at = NOW()
    WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at < NOW()
"""

_SQL_CLAIM = """
    UPDATE scheduled_jobs
    SET status = 'running', started_at = NOW(), attempts = attempts + 1
    WHERE id IN (
        SELECT id FROM scheduled_jobs
        WHERE status = 'pending'
          AND due_at <= NOW() + make_interval(secs => %(grace_s)s::float8)
          AND (expires_at IS NULL OR expires_at >= NOW())
        ORDER BY due_at, id
        LIMIT %(limit)s::int
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id, kind, user_id, due_at, payload, attempts, max_attempts,
              dedupe_key, expires_at
"""

_SQL_DONE = """
    UPDATE scheduled_jobs SET status = 'done', finished_at = NOW(), last_error = NULL
    WHERE id = %(id)s AND status = 'running'
"""

_SQL_FAIL = """
    UPDATE scheduled_jobs SET status = 'failed', finished_at = NOW(), last_error = %(err)s
    WHERE id = %(id)s AND status = 'running'
"""

_SQL_RETRY = """
    UPDATE scheduled_jobs
    SET status = 'pending', due_at = NOW() + make_interval(secs => %(delay_s)s::float8),
        last_error = %(err)s, started_at = NULL
    WHERE id = %(id)s AND status = 'running'
"""

# Claimed but not started because the time budget ran out: give the
# attempt back.
_SQL_RELEASE = """
    UPDATE scheduled_jobs
    SET status = 'pending', attempts = GREATEST(attempts - 1, 0), started_at = NULL
    WHERE id = %(id)s AND status = 'running'
"""

_SQL_PRUNE = """
    DELETE FROM scheduled_jobs
    WHERE status IN ('done', 'expired', 'cancelled', 'failed', 'lost')
      AND finished_at < NOW() - make_interval(days => %(days)s::int)
"""

_SQL_STATS_24H = """
    SELECT
      COUNT(*) FILTER (WHERE status = 'done'      AND finished_at > NOW() - INTERVAL '24 hours'),
      COUNT(*) FILTER (WHERE status = 'failed'    AND finished_at > NOW() - INTERVAL '24 hours'),
      COUNT(*) FILTER (WHERE status = 'lost'      AND finished_at > NOW() - INTERVAL '24 hours'),
      COUNT(*) FILTER (WHERE status = 'expired'   AND finished_at > NOW() - INTERVAL '24 hours'),
      COUNT(*) FILTER (WHERE status = 'pending'),
      COUNT(*) FILTER (WHERE status = 'pending'
                         AND due_at < NOW() - make_interval(mins => %(late_min)s::int)),
      COALESCE(MAX(EXTRACT(EPOCH FROM (started_at - due_at)))
               FILTER (WHERE status = 'done'
                         AND finished_at > NOW() - INTERVAL '24 hours'), 0),
      COALESCE(percentile_cont(0.5) WITHIN GROUP (
                 ORDER BY EXTRACT(EPOCH FROM (started_at - due_at)))
               FILTER (WHERE status = 'done'
                         AND finished_at > NOW() - INTERVAL '24 hours'), 0)
    FROM scheduled_jobs
"""


# ---------- public API ----------

def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("scheduler times must be timezone-aware")
    return dt.astimezone(timezone.utc)


def schedule(conn, kind: str, user_id: Optional[int], due: datetime | timedelta,
             payload: Optional[dict] = None, *, dedupe_key: Optional[str] = None,
             expires_at: Optional[datetime] = None, max_attempts: int = 3,
             now: Optional[datetime] = None) -> int:
    """Store a job and arrange a wake-up; returns the job id.

    ``due`` is an aware ``datetime`` or a delay from now. With
    ``dedupe_key``, an existing *pending* job of the same kind and key is
    moved/updated instead of adding another (e.g. "one wellbeing question
    covering both meals"). ``expires_at``: if the job could not run by then,
    it is dropped (``expired``) instead of arriving hours late.

    The job is committed before the wake-up is published, so a failing
    QStash call only costs precision: the hourly sweep still runs it.
    """
    if not _KIND_RE.match(kind or ""):
        raise ValueError(f"bad job kind {kind!r}")
    now = now or datetime.now(timezone.utc)
    due_at = now + due if isinstance(due, timedelta) else _utc(due)
    exp = _utc(expires_at) if expires_at is not None else None
    params = {
        "kind": kind,
        "user_id": user_id,
        "due_at": due_at,
        "expires_at": exp,
        "payload": _jsonb(payload or {}),
        "dedupe_key": dedupe_key,
        "max_attempts": int(max_attempts),
    }
    with conn.cursor() as cur:
        cur.execute(_SQL_INSERT, params)
        job_id = int(cur.fetchone()[0])
    conn.commit()
    from lib import stage_qa
    if (not stage_qa.active()
            or (kind == "routine.remind" and str((payload or {}).get("slot", "")).startswith("m:"))
            or (kind == "wellbeing.ask" and (payload or {}).get("stage_followup") is True)):
        publish_wakeup(job_id, due_at)
    return job_id


def cancel(conn, kind: str, user_id: Optional[int] = None,
           dedupe_key: Optional[str] = None) -> int:
    """Cancel pending jobs of ``kind`` (optionally for one user / key).
    Returns how many were cancelled."""
    with conn.cursor() as cur:
        cur.execute(_SQL_CANCEL, {"kind": kind, "user_id": user_id,
                                  "dedupe_key": dedupe_key})
        n = cur.rowcount or 0
    conn.commit()
    return n


def pending(conn, user_id: int, kind: Optional[str] = None) -> list[Job]:
    with conn.cursor() as cur:
        cur.execute(_SQL_PENDING, {"user_id": user_id, "kind": kind})
        rows = cur.fetchall()
    return [_row_to_job(r) for r in rows]


def run_due(conn, *, budget=None, max_jobs: int = 200, batch: int = DEFAULT_BATCH,
            grace: timedelta = timedelta(0), prune: bool = False) -> dict:
    """Run every job that is due now. Safe to call concurrently.

    ``budget``: object with ``exhausted()`` (``lib.cronkit.TimeBudget``);
    claimed-but-unstarted jobs are released when it runs out.
    ``grace``: also run jobs due within this margin (QStash wake-ups, to
    absorb clock skew between QStash and the database).
    """
    c = {"done": 0, "retried": 0, "failed": 0, "no_handler": 0, "released": 0,
         "lost": 0, "expired": 0, "pruned": 0, "errors": []}
    c["lost"] = _exec_count(conn, _SQL_MARK_LOST,
                            {"stale_min": int(STALE_RUNNING_AFTER.total_seconds() // 60)})
    c["expired"] = _exec_count(conn, _SQL_EXPIRE, {})
    processed = 0
    while processed < max_jobs:
        if budget is not None and budget.exhausted():
            break
        jobs = _claim(conn, min(batch, max_jobs - processed), grace)
        if not jobs:
            break
        for i, job in enumerate(jobs):
            if budget is not None and budget.exhausted():
                for rest in jobs[i:]:
                    _exec_count(conn, _SQL_RELEASE, {"id": rest.id})
                    c["released"] += 1
                break
            _dispatch(conn, job, c)
            processed += 1
        else:
            continue
        break
    if prune:
        c["pruned"] = _exec_count(conn, _SQL_PRUNE, {"days": PRUNE_AFTER_DAYS})
    return c


def stats_24h(conn, late_minutes: int = 180) -> dict:
    """Numbers for the health monitor."""
    with conn.cursor() as cur:
        cur.execute(_SQL_STATS_24H, {"late_min": int(late_minutes)})
        r = cur.fetchone() or (0,) * 8
    return {
        "done": int(r[0] or 0), "failed": int(r[1] or 0), "lost": int(r[2] or 0),
        "expired": int(r[3] or 0), "pending": int(r[4] or 0),
        "overdue": int(r[5] or 0),
        "max_delay_s": float(r[6] or 0), "median_delay_s": float(r[7] or 0),
    }


# ---------- internals ----------

def _jsonb(value: dict):
    try:
        from psycopg.types.json import Jsonb
        return Jsonb(value)
    except Exception:  # pragma: no cover - psycopg is a hard dependency
        return json.dumps(value)


def _row_to_job(r) -> Job:
    payload = r[4]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    return Job(id=int(r[0]), kind=r[1], user_id=r[2], due_at=r[3],
               payload=payload or {}, attempts=int(r[5] or 0),
               max_attempts=int(r[6] or 1), dedupe_key=r[7], expires_at=r[8])


def _exec_count(conn, sql: str, params: dict) -> int:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        n = cur.rowcount or 0
    conn.commit()
    return max(int(n), 0)


def _claim(conn, limit: int, grace: timedelta) -> list[Job]:
    with conn.cursor() as cur:
        cur.execute(_SQL_CLAIM, {"limit": int(limit),
                                 "grace_s": float(grace.total_seconds())})
        rows = cur.fetchall()
    conn.commit()   # the claim must be visible before any handler runs
    return [_row_to_job(r) for r in rows]


def _dispatch(conn, job: Job, c: dict) -> None:
    fn = get_handler(job.kind)
    if fn is None:
        _exec_count(conn, _SQL_FAIL, {"id": job.id, "err": "no handler for kind"})
        c["no_handler"] += 1
        return
    try:
        fn(conn, job)
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        err = f"{type(exc).__name__}: {exc}"[:500]
        if job.attempts < job.max_attempts:
            delay = exc.delay if isinstance(exc, Retry) else RETRY_DELAY * job.attempts
            _exec_count(conn, _SQL_RETRY, {"id": job.id, "err": err,
                                           "delay_s": float(delay.total_seconds())})
            c["retried"] += 1
        else:
            _exec_count(conn, _SQL_FAIL, {"id": job.id, "err": err})
            c["failed"] += 1
            c["errors"].append({"job_id": job.id, "kind": job.kind,
                                "user_id": job.user_id, "error": err[:200]})
        if not isinstance(exc, Retry):
            _log("scheduler_job_failed", exc=exc, job_id=job.id, kind=job.kind)
        return
    _exec_count(conn, _SQL_DONE, {"id": job.id})
    c["done"] += 1


def _log(event: str, **kw) -> None:
    try:
        from lib.log import error
        error(event, **kw)
    except Exception:
        pass


# ---------- QStash ----------

def qstash_enabled() -> bool:
    return bool(os.environ.get("QSTASH_TOKEN")) and bool(wake_url())


def wake_url() -> str:
    from lib import stage_qa
    if stage_qa.active():
        return stage_qa.MEAL_URL
    url = (os.environ.get("SCHEDULER_WAKE_URL") or "").strip()
    if url:
        return url
    host = (os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or "").strip().strip("/")
    if host and re.match(r"^[A-Za-z0-9.\-]+$", host):
        return f"https://{host}/api/cron_scheduler"
    return ""


def publish_wakeup(job_id: int, due_at: datetime, *, poster=None) -> bool:
    """Ask QStash to POST the wake URL at ``due_at``. Never raises."""
    if not qstash_enabled():
        return False
    try:
        if poster is None:
            import httpx
            poster = httpx.post
        base = (os.environ.get("QSTASH_URL") or "https://qstash.upstash.io").rstrip("/")
        from lib import stage_qa
        namespace = "kw-stage-meal" if stage_qa.active() else "kw-job"
        not_before = int(_utc(due_at).timestamp()) + 2
        resp = poster(
            f"{base}/v2/publish/{wake_url()}",
            headers={
                "Authorization": f"Bearer {os.environ['QSTASH_TOKEN']}",
                "Content-Type": "application/json",
                "Upstash-Not-Before": str(not_before),
                "Upstash-Deduplication-Id": f"{namespace}-{job_id}-{not_before}",
                "Upstash-Retries": "3",
            },
            content=json.dumps({"job_id": job_id}),
            timeout=5,
        )
        ok = 200 <= getattr(resp, "status_code", 0) < 300
        if not ok:
            _log("scheduler_publish_failed", exc=RuntimeError(
                f"QStash HTTP {getattr(resp, 'status_code', '?')}"), job_id=job_id)
        return ok
    except Exception as exc:
        _log("scheduler_publish_failed", exc=exc, job_id=job_id)
        return False


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def verify_qstash_signature(signature: str, body: bytes, *, url: Optional[str] = None,
                            keys: Optional[list[str]] = None,
                            now: Optional[float] = None, leeway_s: int = 60) -> bool:
    """Check an ``Upstash-Signature`` JWT (HS256): signed by the current or
    next signing key, issuer ``Upstash``, subject = our wake URL, not
    expired, and ``body`` claim = base64url(SHA-256 of the raw body).
    Fails closed when no signing key is configured."""
    if keys is None:
        keys = [k for k in (os.environ.get("QSTASH_CURRENT_SIGNING_KEY"),
                            os.environ.get("QSTASH_NEXT_SIGNING_KEY")) if k]
    if not keys or not signature:
        return False
    try:
        header_b64, claims_b64, sig_b64 = signature.split(".")
        header = json.loads(_b64url_decode(header_b64))
        if header.get("alg") != "HS256":
            return False
        signing_input = f"{header_b64}.{claims_b64}".encode()
        given = _b64url_decode(sig_b64)
        if not any(hmac.compare_digest(
                hmac.new(k.encode(), signing_input, hashlib.sha256).digest(), given)
                for k in keys):
            return False
        claims = json.loads(_b64url_decode(claims_b64))
    except Exception:
        return False
    now = time.time() if now is None else now
    if claims.get("iss") != "Upstash":
        return False
    expected_url = url if url is not None else wake_url()
    if expected_url and claims.get("sub") != expected_url:
        return False
    if "exp" in claims and now > float(claims["exp"]) + leeway_s:
        return False
    if "nbf" in claims and now < float(claims["nbf"]) - leeway_s:
        return False
    body_hash = base64.urlsafe_b64encode(hashlib.sha256(body or b"").digest()).decode()
    return (claims.get("body") or "").rstrip("=") == body_hash.rstrip("=")
