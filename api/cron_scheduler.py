"""Delayed-job dispatcher (``lib/scheduler.py``) — two entry points.

``GET``  — Vercel Cron, hourly at :00 UTC (same minute as the other hourly
           crons, so Neon wakes once). Sweeps every overdue job: lost QStash
           messages, jobs scheduled without QStash, jobs released by a time
           budget. Also marks stale ``running`` jobs ``lost`` and prunes
           finished jobs older than 30 days. Auth: ``CRON_SECRET``.
           Recorded in ``cron_runs`` as ``cron_scheduler``.

``POST`` — Upstash QStash wake-up at a job's due time (published by
           ``scheduler.schedule``). Runs whatever is due (± 60 s clock
           grace). Auth: ``Upstash-Signature`` verified against
           ``QSTASH_CURRENT_SIGNING_KEY`` / ``QSTASH_NEXT_SIGNING_KEY``.
           Recorded as ``cron_scheduler_wake``. A database error returns
           500 so QStash retries; handler errors are stored on the job and
           still return 200 (the job's own retry policy applies).

Both are safe to run concurrently and more than once: jobs are claimed
atomically (see the module docstring of ``lib/scheduler.py``).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import scheduler
from lib.cronkit import TimeBudget, authorized, in_quiet_hours, quiet_skip_result
from lib.database import finish_cron_run, get_conn, init_db, start_cron_run
from lib.log import error, http_handler, setup_sentry

setup_sentry("cron_scheduler")

_MAX_BODY = 64 * 1024


def _authorized(headers) -> bool:
    """Constant-time bearer check; fails closed if CRON_SECRET is unset."""
    return authorized(headers)


class handler(BaseHTTPRequestHandler):
    @http_handler("cron_scheduler")
    def do_GET(self):
        if not _authorized(self.headers):
            self.send_response(401)
            self.end_headers()
            return
        # Quiet hours: the sweep is only the backstop for lost QStash
        # messages, so it can wait until morning. Without QStash the sweep
        # is the only thing that runs jobs, so it never skips.
        if in_quiet_hours() and scheduler.qstash_enabled():
            self._reply(200, quiet_skip_result())
            return
        try:
            result = run_scheduler(source="cron")
            code = 200
        except Exception as exc:
            error("cron_scheduler_failed", exc=exc)
            result, code = {"ok": False, "error": "internal"}, 200
        self._reply(code, result)

    @http_handler("cron_scheduler")
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > _MAX_BODY:
            self._reply(413, {"ok": False})
            return
        body = self.rfile.read(length) if length else b""
        if not scheduler.verify_qstash_signature(
                self.headers.get("Upstash-Signature", ""), body):
            self._reply(401, {"ok": False})
            return
        try:
            from lib import stage_qa
            if stage_qa.active():
                result = run_scheduler(source="qstash", job_id=json.loads(body)["job_id"])
            else:
                result = run_scheduler(source="qstash")
            code = 200
        except Exception as exc:
            error("cron_scheduler_wake_failed", exc=exc)
            # 5xx → QStash redelivers later; the hourly sweep is the backstop.
            result, code = {"ok": False, "error": "internal"}, 500
        self._reply(code, result)

    def _reply(self, code: int, payload: dict) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload, default=str).encode())


def run_scheduler(source: str = "cron", job_id=None) -> dict:
    """Run due jobs; ``source`` is ``cron`` (hourly sweep) or ``qstash``."""
    name = "cron_scheduler" if source == "cron" else "cron_scheduler_wake"
    conn = get_conn()
    run_id: int | None = None
    run_id = start_cron_run(conn, name)
    status = "ok"
    err_repr: str | None = None
    result: dict = {"ok": True}
    try:
        init_db(conn)
        from lib import stage_qa
        if stage_qa.active():
            from lib import stage_meals
            if source != "qstash":
                raise RuntimeError("No general sweep on staging")
            result = {"ok": True, "source": "staging_meals", **stage_meals.tick(conn, job_id)}
            return result
        counters = scheduler.run_due(
            conn,
            budget=TimeBudget(),
            grace=scheduler.WAKE_GRACE if source == "qstash" else timedelta(0),
            prune=(source == "cron"),
        )
        result = {
            "ok": True,
            "source": source,
            **counters,
            "ran_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        status = "error"
        err_repr = repr(exc)
        raise
    finally:
        try:
            finish_cron_run(conn, run_id, status,
                            result if status == "ok" else None, err_repr)
        except Exception:
            pass  # never let cron-status logging mask the real run outcome
        try:
            conn.close()
        except Exception:
            pass
    return result
