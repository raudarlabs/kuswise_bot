"""Stream I: seasonal tips and "holiday table" guides (RELEASE_2_0_PLAN 4.9, N16).

Texts come from stream K's ``lib/data/seasonal_tips.json``. At most one
message a day and:

* the **tip of the month** once a month, in the first ``MONTH_TIP_DAYS``
  days of the user's local month;
* a **holiday guide** ``HOLIDAY_LEAD_DAYS`` .. 1 days before a holiday
  (Christmas Eve, New Year, Easter). Easter is computed with the Orthodox
  paschalion: 2 May 2027, as confirmed by stream P (PLATFORM_CHECKS.md).

Sent by the hourly morning cron (``api/cron_good_morning.py``, ``# stream
I`` block) to users whose local time is in ``SEND_HOURS``: after the
morning greeting, so the two do not arrive together. Only to users who
finished onboarding, logged a meal in the last ``ACTIVE_DAYS`` days, are
not muted (``nudge_optout``) or blocked, and did not switch the tips off
(button under every tip, ``ins:so`` / ``ins:son``). Behind the ``insights``
flag.
"""
from __future__ import annotations

import html
import json
import os
import time as _time
from datetime import date, timedelta

from lib import flags
from lib import i18n as i18n_mod
from lib.log import error

FLAG = "insights"
SEND_HOURS = (11, 14)          # local hour window, [from, to)
MONTH_TIP_DAYS = 10
HOLIDAY_LEAD_DAYS = 3
ACTIVE_DAYS = 30
LIMIT = 500

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "seasonal_tips.json")
_cache: dict | None = None


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(f"insights_i.{key}", locale=locale, **kw)


def load() -> dict:
    global _cache
    if _cache is None:
        with open(_PATH, encoding="utf-8") as f:
            _cache = json.load(f)
    return _cache


def orthodox_easter(year: int) -> date:
    """Orthodox Easter (Julian computus, shifted to the Gregorian calendar;
    valid 1900-2099). 2027 -> 2 May."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=13)


def holiday_date(holiday: dict, year: int) -> date | None:
    rule = (holiday.get("date") or {}).get("rule")
    if rule == "fixed":
        d = holiday["date"]
        return date(year, int(d["month"]), int(d["day"]))
    if rule == "movable" and holiday.get("id") == "velykden":
        return orthodox_easter(year)
    return None   # "any": birthdays etc., not scheduled


def due_item(today: date, month_stamp: str | None, holiday_stamp: str | None) -> tuple[str, dict] | None:
    """What to send today: ``("holiday", h)``, ``("month", m)`` or None."""
    data = load()
    for h in data.get("holidays", []):
        hd = holiday_date(h, today.year)
        if hd is None:
            continue
        if hd - timedelta(days=HOLIDAY_LEAD_DAYS) <= today < hd:
            if holiday_stamp != f"{h['id']}:{hd.year}":
                return "holiday", h
    if today.day <= MONTH_TIP_DAYS and month_stamp != today.strftime("%Y-%m"):
        for m in data.get("months", []):
            if int(m.get("month", 0)) == today.month:
                return "month", m
    return None


def _loc(value: dict, locale: str):
    return value.get(locale) or value.get("uk") or value.get("en")


def month_text(item: dict, locale: str) -> str:
    month_name = _t(f"month_{item['month']}", locale)
    lines = [_t("seasonal_month_title", locale, month=month_name), "",
             html.escape(_loc(item["tip"], locale), quote=False)]
    in_season = _loc(item.get("in_season") or {}, locale) or []
    if in_season:
        lines += ["", _t("seasonal_in_season", locale,
                         items=html.escape(", ".join(in_season), quote=False))]
    return "\n".join(lines)


def holiday_text(item: dict, locale: str) -> str:
    g = _loc(item["guide"], locale)
    lines = [f"🎉 <b>{html.escape(g['title'], quote=False)}</b>", "",
             html.escape(g["intro"], quote=False), ""]
    lines += [f"• {html.escape(tip, quote=False)}" for tip in g.get("tips", [])]
    lines += ["", html.escape(g.get("closing", ""), quote=False)]
    return "\n".join(lines).strip()


def keyboard(locale: str, off: bool = False) -> dict:
    if off:
        return {"inline_keyboard": [[{"text": _t("seasonal_btn_on", locale), "callback_data": "ins:son"}]]}
    return {"inline_keyboard": [[{"text": _t("seasonal_btn_off", locale), "callback_data": "ins:so"}]]}


# ---------- storage ----------

def set_off(conn, user_id: int, off: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO insight_prefs (user_id, seasonal_off) VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE SET seasonal_off = EXCLUDED.seasonal_off,
                   updated_at = NOW()""",
            (user_id, bool(off)),
        )
    conn.commit()


def _stamp(conn, user_id: int, kind: str, value: str, today: str) -> None:
    col = "seasonal_holiday" if kind == "holiday" else "seasonal_month"
    with conn.cursor() as cur:
        cur.execute(
            f"""INSERT INTO insight_prefs (user_id, {col}, seasonal_sent_on) VALUES (%s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET {col} = EXCLUDED.{col},
                    seasonal_sent_on = EXCLUDED.seasonal_sent_on, updated_at = NOW()""",
            (user_id, value, today),
        )
    conn.commit()


def cohort(conn, limit: int = LIMIT) -> list[dict]:
    """Users in the local send window who may get a seasonal message today."""
    from lib.cohorts import _USERS_LOCAL, _in_hours, _params
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT ul.user_id, COALESCE(ul.lang, 'en'), TO_CHAR(ul.lnow, 'YYYY-MM-DD'),
               ip.seasonal_month, ip.seasonal_holiday
        FROM ul
        LEFT JOIN insight_prefs ip ON ip.user_id = ul.user_id
        WHERE COALESCE(ul.nudge_optout, 0) = 0
          AND ul.onboarding_step = 'done'
          AND {_in_hours(SEND_HOURS)}
          AND COALESCE(ip.seasonal_off, FALSE) = FALSE
          AND (ip.seasonal_sent_on IS NULL OR ip.seasonal_sent_on < TO_CHAR(ul.lnow, 'YYYY-MM-DD'))
          AND EXISTS (SELECT 1 FROM meals m WHERE m.user_id = ul.user_id
                      AND m.date >= TO_CHAR(ul.lnow - make_interval(days => %(active_days)s::int),
                                            'YYYY-MM-DD'))
        ORDER BY ul.user_id
        LIMIT %(limit)s::int
    """
    with conn.cursor() as cur:
        cur.execute(sql, _params(SEND_HOURS, limit, active_days=ACTIVE_DAYS))
        rows = cur.fetchall() or []
    return [{"user_id": r[0], "lang": r[1], "local_date": r[2], "month_stamp": r[3],
             "holiday_stamp": r[4]} for r in rows]


def send_due_seasonal(conn, budget=None, sender=None) -> dict:
    """Send today's seasonal messages. Returns counters for ``cron_runs``."""
    c = {"sent_month": 0, "sent_holiday": 0, "skipped_blocked": 0, "failed": 0, "deferred": 0}
    if flags.mode(FLAG) == "off":
        return {"skipped": "flag_off"}
    from lib.cronkit import SEND_DELAY_S, send_with_autoblock
    for u in cohort(conn):
        uid = u["user_id"]
        if not flags.is_enabled(FLAG, uid):
            continue
        if budget is not None and budget.exhausted():
            c["deferred"] += 1
            continue
        try:
            today = date.fromisoformat(u["local_date"])
            item = due_item(today, u["month_stamp"], u["holiday_stamp"])
            if item is None:
                continue
            kind, data = item
            locale = u["lang"] if u["lang"] in ("uk", "en") else "uk"
            text = holiday_text(data, locale) if kind == "holiday" else month_text(data, locale)
            from lib import notify
            outcome = notify.deliver(conn, uid, "idea", text, keyboard(locale),
                                     send_fn=lambda: send_with_autoblock(conn, uid, text, keyboard(locale),
                                                                         sender=sender))
            if outcome == "blocked":
                c["skipped_blocked"] += 1
                continue
            if outcome in ("dropped", "later"):
                c["dropped"] = c.get("dropped", 0) + 1
                continue
            if outcome not in ("sent", "pushed"):
                c["failed"] += 1
                continue
            if kind == "holiday":
                hd = holiday_date(data, today.year)
                _stamp(conn, uid, "holiday", f"{data['id']}:{hd.year if hd else today.year}",
                       today.isoformat())
                c["sent_holiday"] += 1
            else:
                _stamp(conn, uid, "month", today.strftime("%Y-%m"), today.isoformat())
                c["sent_month"] += 1
            if sender is None:
                _time.sleep(SEND_DELAY_S)
        except Exception as exc:
            c["failed"] += 1
            error("seasonal_send_failed", exc=exc, user_id=uid)
            try:
                conn.rollback()
            except Exception:
                pass
    return c
