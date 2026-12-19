"""One gate for every proactive message (flag ``notify_hub``).

Every message the user did not just ask for goes through ``send``:

    status, resp = notify.send(conn, uid, "day_nudge",
                               telegram=lambda: send_with_autoblock(conn, uid, text, kb),
                               text=text)

With the flag off for the user, ``send`` only calls ``telegram()``: today's
behaviour, byte for byte. With it on, the rules the owner accepted (19.12):

- categories (``KINDS``): service is never capped; reminders, summaries,
  ideas, offers are;
- at most ``DAILY_CAP`` capped messages per user-local day, over it a message
  is dropped (not postponed); everything but summaries keeps one slot free
  for the evening summary;
- one a day per group: the evening summary or nudge, the weekly check-in
  and recap, ideas, offers; the morning message at most 3 a week;
- nothing but service at night (23:30-05:00 local) or while the user was
  active in the last ``ACTIVE_MIN`` minutes;
- ``PAUSE_AFTER`` capped messages without any reaction in a row -> a pause
  (said once) until the user writes, logs or opens a push;
- the summaries / ideas / offers switches (``notify_prefs``); offers start
  off on push;
- one channel: push when the user has an iPhone app device, else Telegram.

Each decision is a ``notify_log`` row (kind, category, channel, status,
reason), so every kind can be measured.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

FLAG = "notify_hub"
DAILY_CAP = 4
ACTIVE_MIN = 10
PAUSE_AFTER = 3
MORNING_PER_WEEK = 3

# kind -> (category, app route opened by the push, push ttl in seconds)
KINDS: dict[str, tuple[str, str, int]] = {
    "meal_reminder": ("reminders", "/add", 4500),
    "water_reminder": ("reminders", "/today/water", 4500),
    "day_summary": ("summaries", "/diary/day", 10800),
    "day_nudge": ("summaries", "/diary/day", 10800),
    "weekly": ("summaries", "/progress", 10800),
    "weight_checkin": ("summaries", "/add/weight", 10800),
    "idea": ("ideas", "/today/recipe", 10800),
    "morning": ("ideas", "/today", 10800),
    "streak": ("ideas", "/today", 10800),
    "winback": ("ideas", "/today", 10800),
    "wellbeing": ("followup", "/add/mood", 7200),
    "offer": ("offers", "/profile/premium", 10800),
    "billing": ("service", "/profile/subscription", 10800),
    "service": ("service", "/today", 10800),
}
CATEGORIES = ("service", "followup", "reminders", "summaries", "ideas", "offers")
# "followup": an answer the person asked for themselves (the wellbeing question
# after a meal, at the delay they chose). It has its own off switch and daily
# limit (lib/wellbeing.py), so only the night rule applies here: no activity
# wait, no switches, and it neither uses nor takes the daily room.
UNCAPPED = ("service", "followup")
SWITCHES = ("summaries", "ideas", "offers")
# Capped messages already sent today before this category is refused.
# Everything but summaries stops one earlier, so the evening summary (the
# message people ask for most) always has its slot.
_ROOM = {"reminders": DAILY_CAP - 1, "summaries": DAILY_CAP, "ideas": DAILY_CAP - 1,
         "offers": DAILY_CAP - 1}
# One a day per group. The evening summary and the "no entries" nudge are one
# group; the weekly weight question and the weekly recap another, so a Monday
# check-in does not take the evening summary's place.
_GROUP = {"day_summary": "evening", "day_nudge": "evening", "weekly": "weekly",
          "weight_checkin": "weekly"}
_PER_DAY_GROUPS = ("evening", "weekly", "ideas", "offers")


def group_of(kind: str) -> str | None:
    g = _GROUP.get(kind)
    if g:
        return g
    cat = category_of(kind)
    return cat if cat in _PER_DAY_GROUPS else None


def enabled(user_id: int | None) -> bool:
    from lib import flags
    return flags.is_enabled(FLAG, user_id)


def category_of(kind: str) -> str:
    return KINDS.get(kind, ("service", "/today", 10800))[0]


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


# ------------------------------------------------------------ activity --

def touch_active(conn, user_id: int) -> None:
    """The user wrote, tapped, logged or used the app: reset the silence
    counter and lift a pause. Never raises."""
    if not user_id or not enabled(user_id):
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO notify_state (user_id, last_active_at, unanswered) VALUES (%s, now(), 0) "
                "ON CONFLICT (user_id) DO UPDATE SET last_active_at = now(), unanswered = 0, "
                "paused_notice_at = NULL",
                (user_id,),
            )
        conn.commit()
    except Exception as exc:
        _rollback(conn)
        from lib.log import error
        error("notify_touch_failed", exc=exc, user_id=user_id)


def opened(conn, user_id: int, log_id: Any) -> bool:
    try:
        lid = int(log_id)
    except (TypeError, ValueError):
        return False
    with conn.cursor() as cur:
        cur.execute("UPDATE notify_log SET opened_at = COALESCE(opened_at, now()) "
                    "WHERE id = %s AND user_id = %s", (lid, user_id))
        found = (cur.rowcount or 0) > 0
    conn.commit()
    if found:
        touch_active(conn, user_id)
    return found


# --------------------------------------------------------------- prefs --

def prefs(conn, user_id: int) -> dict[str, bool | None]:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT summaries, ideas, offers FROM notify_prefs WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
    except Exception:
        _rollback(conn)
        row = None
    return dict(zip(SWITCHES, row)) if row else {k: None for k in SWITCHES}


def effective_prefs(conn, user_id: int, profile: dict | None, on_push: bool) -> dict[str, bool]:
    """Switch values as the user sees them. Defaults: summaries and ideas
    follow the old single switch (``nudge_optout``); offers are on in
    Telegram (today's behaviour) and off on push (opt-in)."""
    p = prefs(conn, user_id)
    quiet = bool((profile or {}).get("nudge_optout"))
    return {
        "summaries": (not quiet) if p["summaries"] is None else bool(p["summaries"]),
        "ideas": (not quiet) if p["ideas"] is None else bool(p["ideas"]),
        "offers": (not on_push) if p["offers"] is None else bool(p["offers"]),
    }


def set_prefs(conn, user_id: int, values: dict[str, bool]) -> None:
    cols = [k for k in SWITCHES if k in values]
    if not cols:
        return
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO notify_prefs (user_id, {', '.join(cols)}) VALUES (%s, {', '.join(['%s'] * len(cols))}) "
            f"ON CONFLICT (user_id) DO UPDATE SET {', '.join(f'{c} = EXCLUDED.{c}' for c in cols)}",
            (user_id, *[bool(values[c]) for c in cols]),
        )
    conn.commit()


# ---------------------------------------------------------------- gate --

class Decision:
    def __init__(self, allow: bool, channel: str = "telegram", reason: str = "",
                 pause_notice: bool = False):
        self.allow, self.channel, self.reason, self.pause_notice = allow, channel, reason, pause_notice


def _local(conn, user_id: int, profile: dict | None) -> datetime:
    from lib import datehelpers
    if profile is None:
        from lib.database import get_profile
        profile = get_profile(conn, user_id) or {}
    return datehelpers.now_user(profile)


def is_night(local: datetime) -> bool:
    from lib import routine
    return routine.is_night(local)


def _counts(conn, user_id: int, day: str) -> tuple[int, dict[str, int], int]:
    """(capped sent today, sent today per group, morning messages in 7 days)."""
    with conn.cursor() as cur:
        cur.execute("SELECT kind, count(*) FROM notify_log WHERE user_id = %s AND local_date = %s "
                    "AND status IN ('sent', 'pushed') GROUP BY kind", (user_id, day))
        per_kind = {r[0]: int(r[1]) for r in cur.fetchall() or []}
        cur.execute("SELECT count(*) FROM notify_log WHERE user_id = %s AND kind = 'morning' "
                    "AND status IN ('sent', 'pushed') AND created_at > now() - INTERVAL '7 days'",
                    (user_id,))
        mornings = int((cur.fetchone() or [0])[0])
    capped = sum(v for k, v in per_kind.items() if category_of(k) not in UNCAPPED)
    per: dict[str, int] = {}
    for k, v in per_kind.items():
        g = group_of(k)
        if g:
            per[g] = per.get(g, 0) + v
    return capped, per, mornings


def _state(conn, user_id: int) -> tuple[datetime | None, int, datetime | None]:
    with conn.cursor() as cur:
        cur.execute("SELECT last_active_at, unanswered, paused_notice_at FROM notify_state WHERE user_id = %s",
                    (user_id,))
        row = cur.fetchone()
    return (row[0], int(row[1] or 0), row[2]) if row else (None, 0, None)


def decide(conn, user_id: int, kind: str, profile: dict | None = None,
           now: datetime | None = None) -> Decision:
    from lib import push
    category = category_of(kind)
    on_push = push.has_device(conn, user_id)
    channel = "push" if on_push else "telegram"
    if category == "service":
        return Decision(True, channel)
    now = now or datetime.now(timezone.utc)
    local = _local(conn, user_id, profile)
    if is_night(local):
        return Decision(False, channel, "night")
    if category == "followup":
        return Decision(True, channel)
    if category in SWITCHES:
        if profile is None:
            from lib.database import get_profile
            profile = get_profile(conn, user_id) or {}
        if not effective_prefs(conn, user_id, profile, on_push)[category]:
            return Decision(False, channel, "switched_off")
    last_active, unanswered, notice_at = _state(conn, user_id)
    if last_active and now - last_active < timedelta(minutes=ACTIVE_MIN):
        return Decision(False, channel, "active")
    if unanswered >= PAUSE_AFTER:
        return Decision(False, channel, "paused", pause_notice=notice_at is None)
    capped, per, mornings = _counts(conn, user_id, local.date().isoformat())
    if capped >= _ROOM[category]:
        return Decision(False, channel, "daily_cap")
    group = group_of(kind)
    if group and per.get(group, 0) >= 1:
        return Decision(False, channel, "category_cap")
    if kind == "morning" and mornings >= MORNING_PER_WEEK:
        return Decision(False, channel, "morning_week")
    return Decision(True, channel)


def _log(conn, user_id: int, kind: str, channel: str | None, status: str, reason: str,
         profile: dict | None) -> int | None:
    try:
        day = _local(conn, user_id, profile).date().isoformat()
        with conn.cursor() as cur:
            cur.execute("INSERT INTO notify_log (user_id, kind, category, channel, status, reason, local_date) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                        (user_id, kind, category_of(kind), channel, status, reason or None, day))
            lid = int(cur.fetchone()[0])
            if status in ("sent", "pushed") and category_of(kind) not in UNCAPPED:
                cur.execute("INSERT INTO notify_state (user_id, unanswered) VALUES (%s, 1) "
                            "ON CONFLICT (user_id) DO UPDATE SET unanswered = notify_state.unanswered + 1",
                            (user_id,))
        conn.commit()
        return lid
    except Exception as exc:
        _rollback(conn)
        from lib.log import error
        error("notify_log_failed", exc=exc, user_id=user_id, kind=kind)
        return None


def _push_title(kind: str, locale: str) -> str:
    from lib import i18n as i18n_mod
    key = f"notify.title_{kind}"
    text = i18n_mod.t(key, locale=locale)
    return i18n_mod.t("notify.title_default", locale=locale) if text == key else text


def _pause_notice(conn, user_id: int, profile: dict | None, channel: str) -> None:
    from lib import i18n as i18n_mod
    locale = i18n_mod.locale_of(profile or {})
    text = i18n_mod.t("notify.paused", locale=locale)
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE notify_state SET paused_notice_at = now() WHERE user_id = %s", (user_id,))
        conn.commit()
        if channel == "push":
            from lib import push
            from lib.telegram_helpers import html_to_plain
            push.send(conn, user_id, _push_title("service", locale), html_to_plain(text),
                      {"kind": "service", "url": "/today"}, 10800, "service")
        else:
            from lib.cronkit import send_with_autoblock
            send_with_autoblock(conn, user_id, text)
        _log(conn, user_id, "service", channel, "pushed" if channel == "push" else "sent", "pause_notice",
             profile)
    except Exception as exc:
        _rollback(conn)
        from lib.log import error
        error("notify_pause_notice_failed", exc=exc, user_id=user_id)


def send(conn, user_id: int, kind: str, *, telegram: Callable[[], Any], text: str = "",
         push_body: str | None = None, profile: dict | None = None,
         push_ok: bool = True) -> tuple[str, Any]:
    status, result, _ = _send(conn, user_id, kind, telegram, text, push_body, profile, push_ok)
    return status, result


def _send(conn, user_id: int, kind: str, telegram: Callable[[], Any], text: str,
          push_body: str | None, profile: dict | None, push_ok: bool) -> tuple[str, Any, str]:
    """Deliver one proactive message. Returns ``(status, telegram_result)``:
    status is ``"sent"`` (Telegram was called; check its result as before),
    ``"pushed"`` or ``"dropped"`` (``telegram_result`` is None for both).

    ``telegram``: the caller's own send, called at most once.
    ``text`` / ``push_body``: the message (HTML allowed) and an optional
    shorter push text. ``push_ok=False`` keeps a message in Telegram (a
    picture, a question the chat must answer)."""
    if not enabled(user_id):
        return "sent", telegram(), ""
    try:
        d = decide(conn, user_id, kind, profile)
    except Exception as exc:
        _rollback(conn)
        from lib.log import error
        error("notify_decide_failed", exc=exc, user_id=user_id, kind=kind)
        d = Decision(True, "telegram", "decide_failed")
    if not d.allow:
        _log(conn, user_id, kind, d.channel, "dropped", d.reason, profile)
        if d.pause_notice:
            _pause_notice(conn, user_id, profile, d.channel)
        return "dropped", None, d.reason
    if d.channel == "push" and push_ok:
        from lib import i18n as i18n_mod
        from lib import push
        from lib.telegram_helpers import html_to_plain
        if profile is None:
            from lib.database import get_profile
            profile = get_profile(conn, user_id) or {}
        locale = i18n_mod.locale_of(profile)
        lid = _log(conn, user_id, kind, "push", "pushed", d.reason, profile)
        _, url, ttl = KINDS.get(kind, ("service", "/today", 10800))
        body = html_to_plain(push_body if push_body is not None else text)
        if push.send(conn, user_id, _push_title(kind, locale), body,
                     {"id": str(lid or ""), "kind": kind, "url": url}, ttl, kind):
            return "pushed", None, d.reason
        if lid:
            with conn.cursor() as cur:
                cur.execute("UPDATE notify_log SET status = 'failed', reason = 'push_failed' WHERE id = %s",
                            (lid,))
            conn.commit()
        # Expo refused (no live device any more): fall back to Telegram.
    result = telegram()
    failed = result in ("blocked", "failed") or (isinstance(result, dict) and result.get("ok") is False)
    _log(conn, user_id, kind, "telegram", "failed" if failed else "sent", d.reason, profile)
    return "sent", result, d.reason


# Drops worth trying again at the next cron fire (the user may be gone or
# awake by then); every other drop is final for the day.
RETRY_REASONS = ("active", "night")


def deliver(conn, user_id: int, kind: str, text: str, reply_markup: dict | None = None, *,
            push_body: str | None = None, profile: dict | None = None, push_ok: bool = True,
            sender=None, send_fn: Callable[[], str] | None = None) -> str:
    """``send`` for crons and jobs, on top of ``cronkit.send_with_autoblock``.

    Returns ``"sent"`` / ``"blocked"`` / ``"failed"`` (Telegram, as before),
    ``"pushed"``, ``"dropped"`` (final: stamp as if sent, so the cron does not
    ask again today) or ``"later"`` (do not stamp; the next fire may send).
    ``send_fn``: the caller's own Telegram send returning that outcome
    (default: ``send_with_autoblock`` of ``text``)."""
    from lib.cronkit import send_with_autoblock
    box: dict[str, str] = {}

    def _tg():
        if send_fn is not None:
            box["outcome"] = send_fn()
        else:
            box["outcome"] = send_with_autoblock(conn, user_id, text, reply_markup, sender=sender)
        return box["outcome"]

    status, _, reason = _send(conn, user_id, kind, _tg, text, push_body, profile, push_ok)
    if status == "sent":
        return box.get("outcome", "failed")
    if status == "dropped":
        return "later" if reason in RETRY_REASONS else "dropped"
    return status


def precheck(conn, user_id: int, kind: str, profile: dict | None = None) -> str:
    """Before work that costs money (an AI summary): ``"ok"``, ``"later"``
    or ``"dropped"`` (final; logged here). Flag off: ``"ok"``."""
    if not enabled(user_id):
        return "ok"
    try:
        d = decide(conn, user_id, kind, profile)
    except Exception:
        _rollback(conn)
        return "ok"
    if d.allow:
        return "ok"
    if d.reason in RETRY_REASONS:
        return "later"
    _log(conn, user_id, kind, d.channel, "dropped", d.reason, profile)
    if d.pause_notice:
        _pause_notice(conn, user_id, profile, d.channel)
    return "dropped"


def first_sentence(text: str, limit: int = 170) -> str:
    """The push body for a long message: its first sentence, plain text."""
    import re
    from lib.telegram_helpers import html_to_plain
    plain = " ".join(html_to_plain(text or "").split())
    m = re.match(r"(.+?[.!?…])(\s|$)", plain)
    out = m.group(1) if m else plain
    return out if len(out) <= limit else out[:limit - 1].rstrip() + "…"


def allowed_now(conn, user_id: int, kind: str, profile: dict | None = None) -> bool:
    """For callers that must decide before a side effect (a stamp written
    before the send): True when ``send`` would deliver now. Flag off: True."""
    if not enabled(user_id):
        return True
    try:
        return decide(conn, user_id, kind, profile).allow
    except Exception:
        _rollback(conn)
        return True


def stats(conn, days: int = 7) -> list[dict]:
    """Per kind over the last ``days``: sent, pushed, dropped, opened."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT kind, count(*) FILTER (WHERE status = 'sent'), count(*) FILTER (WHERE status = 'pushed'), "
            "count(*) FILTER (WHERE status = 'dropped'), "
            "count(*) FILTER (WHERE opened_at IS NOT NULL AND opened_at < created_at + INTERVAL '1 hour') "
            "FROM notify_log WHERE created_at > now() - make_interval(days => %s) GROUP BY kind ORDER BY kind",
            (days,),
        )
        return [{"kind": r[0], "sent": r[1], "pushed": r[2], "dropped": r[3], "opened_1h": r[4]}
                for r in cur.fetchall() or []]
