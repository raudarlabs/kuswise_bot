"""Only the staging bot may deliver opted-in meal reminders to both channels."""
from datetime import datetime, timedelta, timezone

from lib import database, notify, push, routine, scheduler, stage_qa

KIND = "meal_reminder"
DATABASE = "kuswise_staging"


def authorized():
    return (stage_qa.active() and scheduler.qstash_enabled()
            and scheduler.wake_url() == stage_qa.MEAL_URL and stage_qa.verified_bot())


def deliver(conn, uid, profile, text, telegram):
    from lib import i18n
    from lib.telegram_helpers import html_to_plain

    if not authorized():
        return "dropped", None
    # One shared routine_sent claim, two independent delivery attempts.
    pushed = False
    if push.has_device(conn, uid):
        lid = notify._log(conn, uid, KIND, "push", "pending", "staging", profile)
        try:
            title = notify._push_title(KIND, i18n.locale_of(profile))
            pushed = push.send(conn, uid, title, html_to_plain(text),
                               {"id": str(lid or ""), "kind": KIND, "url": "/add"}, 300, KIND)
        except Exception:
            conn.rollback()
        if lid:
            try:
                conn.execute("UPDATE notify_log SET status=%s WHERE id=%s",
                             ("pushed" if pushed else "failed", lid))
                conn.commit()
            except Exception:
                conn.rollback()
    if uid > 0 and stage_qa.has_test_settings(conn, uid):
        try:
            result = telegram()
        except Exception:
            result = None
        ok = isinstance(result, dict) and result.get("ok") is True
        notify._log(conn, uid, KIND, "telegram", "sent" if ok else "failed", "staging", profile)
        return "sent", result
    return ("pushed" if pushed else "dropped"), None


def arm(conn, now):
    # Discard only overdue meal jobs from the disabled queue. Never replay a backlog.
    conn.execute("""UPDATE scheduled_jobs SET status='expired',finished_at=now()
        WHERE kind='routine.remind' AND payload->>'slot' LIKE 'm:%'
        AND status='pending' AND due_at < now()-interval '5 minutes'""")
    users = conn.execute("""SELECT user_id FROM routine_prefs
        WHERE meals_on AND paused_at IS NULL""").fetchall()
    conn.commit()
    added = 0
    for uid, in users:
        profile = database.get_profile(conn, uid)
        if profile and not profile.get("blocked_at") and not profile.get("nudge_optout"):
            added += routine.plan(conn, uid, profile, now=now)
    # Repair any missing wake-ups after a deployment or provider outage.
    # QStash deduplicates identical publications, SQL also claims each job only once.
    jobs = conn.execute("""SELECT j.id,j.due_at FROM scheduled_jobs j
        JOIN routine_prefs r USING(user_id)
        WHERE j.kind='routine.remind' AND j.payload->>'slot' LIKE 'm:%'
        AND j.status='pending' AND j.due_at > now() AND r.meals_on AND r.paused_at IS NULL""").fetchall()
    conn.commit()
    armed = sum(scheduler.publish_wakeup(jid, due) for jid, due in jobs)
    next_check = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=6)
    if not scheduler.publish_wakeup(0, next_check) or armed != len(jobs):
        raise RuntimeError("QA wakeup unavailable")
    return {"planned": added, "armed": armed}


def tick(conn, job_id):
    if not authorized() or conn.execute("SELECT current_database()").fetchone()[0] != DATABASE:
        raise RuntimeError("Wrong reminder target")
    if type(job_id) is not int:
        raise ValueError("Invalid wakeup")
    now = datetime.now(timezone.utc)
    if job_id == 0:
        return arm(conn, now)
    if job_id < 0:
        return push.check_receipts(conn)
    # Do not run the general sweep, even on a correctly signed wake-up.
    row = conn.execute("""UPDATE scheduled_jobs SET status='running',
            started_at=now(), attempts=attempts+1
        WHERE id=%s AND status='pending' AND kind='routine.remind'
          AND payload->>'slot' LIKE 'm:%%' AND due_at <= now()
          AND due_at >= now()-interval '5 minutes' AND expires_at >= now()
        RETURNING id,kind,user_id,due_at,payload,attempts,max_attempts,dedupe_key,expires_at""",
                       (job_id,)).fetchone()
    conn.commit()
    if not row:
        return {"claimed": 0}
    job = scheduler._row_to_job(row)
    counters = dict(done=0, retried=0, failed=0, no_handler=0, errors=[])
    scheduler._dispatch(conn, job, counters)
    if counters["retried"]:
        due = conn.execute("SELECT due_at FROM scheduled_jobs WHERE id=%s", (job_id,)).fetchone()
        if due:
            scheduler.publish_wakeup(job_id, due[0])
    if conn.execute("SELECT 1 FROM push_tickets WHERE user_id=%s LIMIT 1", (job.user_id,)).fetchone():
        scheduler.publish_wakeup(-job_id, datetime.now(timezone.utc) + timedelta(minutes=16))
    return {k: v for k, v in counters.items() if k != "errors"}
