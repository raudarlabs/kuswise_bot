"""Daily routine: the extended onboarding and eat / drink reminders.

Flag ``routine``. Owner request 2026-12-17: the bot should become part of
the user's day — know when and what they usually eat, remind them to eat and
drink, and suggest food.

Three pieces live here (Telegram wiring is in ``lib/handlers/routine.py``):

**The conversation** ("tell me about yourself"). A short scripted interview:
age and target weight if unknown (they left the basic onboarding so the
first photo comes sooner), then free-text questions — when the user eats,
what they usually eat, how much water, what gets in the way. One model call
turns the answers into a draft (meal times, water, facts to remember, a
short "here is what I understood"). Nothing is stored until the user taps
"save"; the raw answers are dropped at that point.

**The routine**: meal times and water times in the user's local time
(``routine_prefs``). Editable by hand in ``/routine``.

**Reminders**: one ``scheduler`` job per slot (``routine.remind``), planned a
day ahead and re-planned on every fire and by the midnight sweep. Guards, all
checked at send time:

* only with the user's explicit yes (``meals_on`` / ``water_on``), never when
  the bot is blocked or ``/quiet`` is on;
* at most once per slot and day (``routine_sent``), at most ``MAX_PER_DAY``;
* not at night, not more than ``STALE_AFTER`` late (without QStash the
  scheduler is hourly: a late reminder is worse than none);
* no "time to eat" when a meal was logged in the last 90 minutes, no "drink"
  when the water goal is reached;
* three reminders in a row without any reaction pause everything, with one
  message that says so and a button to resume.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone

from lib import flags, scheduler
from lib.log import error

FLAG = "routine"
JOB_KIND = "routine.remind"

MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
MAX_MEAL_SLOTS = 5
MAX_WATER_SLOTS = 4
EARLIEST_MIN = 5 * 60            # 05:00 — earlier "times" are not times
LATEST_MIN = 23 * 60 + 30        # 23:30
NIGHT_FROM_MIN = 23 * 60 + 30    # nothing is sent between 23:30 and 05:00
PLAN_HORIZON = timedelta(hours=24)   # every slot exactly once; each fire plans the next day
STALE_AFTER = timedelta(minutes=75)
SNOOZE = timedelta(minutes=30)
ATE_RECENTLY = timedelta(minutes=90)
PAUSE_AFTER = 3
MAX_PER_DAY = 8
DEFAULT_WATER = ("10:30", "15:00", "18:30")
INTERVIEW_TTL = timedelta(hours=24)
SENT_KEEP_DAYS = 14
OFFER_AFTER_MEALS = 2
MAX_FACTS = 8
ANSWER_MAX_CHARS = 600

FREE_QUESTIONS = ("times", "foods", "water", "habits")
NUMBER_RANGES = {"age": (10, 100), "target": (30, 300)}


def enabled(user_id: int | None) -> bool:
    return bool(user_id) and flags.is_enabled(FLAG, user_id)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# times
# ---------------------------------------------------------------------------

_TIME_RE = re.compile(
    r"(?<!\d)(?<!\d[:.,])([01]?\d|2[0-3])(?:\s?[:.\-]\s?([0-5]\d))?(?![:.,]?\d)")


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def valid_time(value) -> str | None:
    """``"8:5"`` / ``"08:05"`` → ``"08:05"``; None when it is not a daytime."""
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{1,2})\s*", str(value or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59 or not (EARLIEST_MIN <= h * 60 + mi <= LATEST_MIN):
        return None
    return f"{h:02d}:{mi:02d}"


def parse_times(text: str | None, limit: int = MAX_MEAL_SLOTS) -> list[str]:
    """Clock times found in free text ("breakfast at 8, lunch 13:30"),
    sorted, unique, daytime only. Numbers that are part of a decimal or a
    longer number ("1,5 l", "2000 ml") are not times."""
    found: set[int] = set()
    for m in _TIME_RE.finditer(text or ""):
        minutes = int(m.group(1)) * 60 + int(m.group(2) or 0)
        if EARLIEST_MIN <= minutes <= LATEST_MIN:
            found.add(minutes)
    return [_hhmm(x) for x in sorted(found)][:limit]


def type_for_time(hhmm: str) -> str:
    minutes = _minutes(hhmm)
    if minutes < 11 * 60:
        return "breakfast"
    if minutes < 16 * 60:
        return "lunch"
    return "dinner"


def meals_from_times(times: list[str]) -> list[dict]:
    """Meal slots for bare times: the first in each part of the day is the
    main meal, the others are snacks."""
    out, used = [], set()
    for t in sorted(set(times))[:MAX_MEAL_SLOTS]:
        kind = type_for_time(t)
        if kind in used:
            kind = "snack"
        used.add(kind)
        out.append({"type": kind, "time": t})
    return out


def normalize_meals(raw) -> list[dict]:
    """Validate a list of ``{"type", "time"}`` (model output or stored JSON)."""
    out, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        t = valid_time(item.get("time"))
        if not t or t in seen:
            continue
        kind = str(item.get("type") or "").lower()
        if kind not in MEAL_TYPES:
            kind = type_for_time(t)
        seen.add(t)
        out.append({"type": kind, "time": t})
    out.sort(key=lambda m: m["time"])
    return out[:MAX_MEAL_SLOTS]


def default_water_times(meals: list[dict]) -> list[str]:
    """Between the meals when there are at least two of them, else three
    fixed times. Rounded to a quarter of an hour."""
    times = sorted(_minutes(m["time"]) for m in meals)
    if len(times) < 2:
        return list(DEFAULT_WATER)
    mids = [int(round((a + b) / 2 / 15.0) * 15) for a, b in zip(times, times[1:]) if b - a >= 90]
    out = [_hhmm(x) for x in mids][:MAX_WATER_SLOTS]
    return out or list(DEFAULT_WATER)


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------

@dataclass
class Prefs:
    user_id: int
    meals: list[dict] = field(default_factory=list)
    water_times: list[str] = field(default_factory=list)
    meals_on: bool = False
    water_on: bool = False
    unanswered: int = 0
    last_sent_at: datetime | None = None
    paused_at: datetime | None = None
    interview: dict | None = None
    interviewed_at: datetime | None = None
    offered_at: datetime | None = None
    exists: bool = False

    @property
    def any_on(self) -> bool:
        return bool((self.meals_on and self.meals) or (self.water_on and self.water_times))

    def slots(self) -> list[str]:
        """Active slot ids: ``m:13:00`` (meal) / ``w:15:00`` (water)."""
        out = []
        if self.meals_on:
            out += [f"m:{m['time']}" for m in self.meals]
        if self.water_on:
            out += [f"w:{t}" for t in self.water_times]
        return out

    def meal_type(self, hhmm: str) -> str:
        for m in self.meals:
            if m["time"] == hhmm:
                return m["type"]
        return type_for_time(hhmm)


_COLUMNS = ("meals", "water_times", "meals_on", "water_on", "unanswered", "last_sent_at",
            "paused_at", "interview", "interviewed_at", "offered_at")


def _loads(raw, default):
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def get(conn, user_id: int) -> Prefs:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM routine_prefs WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    if not row:
        return Prefs(user_id=user_id)
    interview = _loads(row[7], None)
    return Prefs(
        user_id=user_id,
        meals=normalize_meals(_loads(row[0], [])),
        water_times=[t for t in (valid_time(x) for x in str(row[1] or "").split(",")) if t],
        meals_on=bool(row[2]), water_on=bool(row[3]), unanswered=int(row[4] or 0),
        last_sent_at=row[5], paused_at=row[6],
        interview=interview if isinstance(interview, dict) else None,
        interviewed_at=row[8], offered_at=row[9], exists=True,
    )


def save(conn, user_id: int, **fields) -> None:
    """Upsert the given columns. ``meals`` is a list of dicts, ``water_times``
    a list of ``HH:MM``, ``interview`` a dict or None."""
    values = {}
    for key, value in fields.items():
        if key not in _COLUMNS:
            raise ValueError(f"unknown routine field {key!r}")
        if key == "meals":
            value = json.dumps(normalize_meals(value), ensure_ascii=False)
        elif key == "water_times":
            clean = sorted({t for t in (valid_time(x) for x in value or []) if t})
            value = ",".join(clean[:MAX_WATER_SLOTS])
        elif key == "interview":
            value = json.dumps(value, ensure_ascii=False) if value is not None else None
        values[key] = value
    with conn.cursor() as cur:
        cur.execute("INSERT INTO routine_prefs (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
                    (user_id,))
        if values:
            sets = ", ".join(f"{k} = %s" for k in values)
            extra = ", interview_at = NOW()" if "interview" in values else ""
            cur.execute(f"UPDATE routine_prefs SET {sets}{extra}, updated_at = NOW() WHERE user_id = %s",
                        (*values.values(), user_id))
    conn.commit()


def _exists(conn, sql: str, params: tuple) -> bool:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone() is not None


def ate_since(conn, user_id: int, since: datetime) -> bool:
    return _exists(conn, "SELECT 1 FROM meals WHERE user_id = %s AND created_at >= %s LIMIT 1",
                   (user_id, since.astimezone(timezone.utc).isoformat()))


def active_since(conn, user_id: int, since: datetime) -> bool:
    """Did the user log food or water after ``since``?"""
    if ate_since(conn, user_id, since):
        return True
    return _exists(conn, "SELECT 1 FROM water_logs WHERE user_id = %s AND logged_at >= %s LIMIT 1",
                   (user_id, since))


def meal_count(conn, user_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM meals WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def sent_count(conn, user_id: int, day: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM routine_sent WHERE user_id = %s AND date = %s", (user_id, day))
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def claim(conn, user_id: int, day: str, slot: str) -> bool:
    """Record "this reminder is being sent". False when it already was."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO routine_sent (user_id, date, slot) VALUES (%s, %s, %s)
               ON CONFLICT (user_id, date, slot) DO NOTHING RETURNING slot""",
            (user_id, day, slot))
        row = cur.fetchone()
    conn.commit()
    return row is not None


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------

def _tz(profile: dict | None):
    from lib.datehelpers import user_tz
    return user_tz(profile or {})


def is_night(local: datetime) -> bool:
    minutes = local.hour * 60 + local.minute
    return minutes >= NIGHT_FROM_MIN or minutes < EARLIEST_MIN


def next_due(prefs: Prefs, profile: dict | None, now: datetime | None = None) -> datetime | None:
    """The next reminder (aware, user-local), or None when nothing is on."""
    now = now or _now()
    tz = _tz(profile)
    best = None
    for slot in prefs.slots():
        hhmm = slot[2:]
        for offset in (0, 1):
            d = now.astimezone(tz).date() + timedelta(days=offset)
            due = datetime.combine(d, dtime(*map(int, hhmm.split(":"))), tz)
            if due > now and (best is None or due < best):
                best = due
    return best


def plan(conn, user_id: int, profile: dict | None, prefs: Prefs | None = None,
         now: datetime | None = None) -> int:
    """Schedule every active slot that falls inside the next ``PLAN_HORIZON``
    and has no pending job yet. Returns how many jobs were added."""
    prefs = prefs or get(conn, user_id)
    if prefs.paused_at or not prefs.any_on:
        return 0
    now = now or _now()
    tz = _tz(profile)
    today = now.astimezone(tz).date()
    pending = {j.dedupe_key for j in scheduler.pending(conn, user_id, JOB_KIND)}
    added = 0
    from lib import stage_qa
    for slot in prefs.slots():
        if stage_qa.active() and not slot.startswith("m:"):
            continue
        hh, mm = map(int, slot[2:].split(":"))
        for offset in (0, 1, 2):
            d = today + timedelta(days=offset)
            due = datetime.combine(d, dtime(hh, mm), tz).astimezone(timezone.utc)
            if not (now < due <= now + PLAN_HORIZON):
                continue
            key = f"rt:{user_id}:{d.isoformat()}:{slot}"
            if key in pending:
                continue
            scheduler.schedule(conn, JOB_KIND, user_id, due, {"slot": slot, "date": d.isoformat()},
                               dedupe_key=key, expires_at=due + STALE_AFTER, now=now)
            added += 1
    return added


def replan(conn, user_id: int, profile: dict | None, prefs: Prefs | None = None) -> int:
    """After any change of times or switches: drop what was planned, plan anew."""
    scheduler.cancel(conn, JOB_KIND, user_id=user_id)
    return plan(conn, user_id, profile, prefs)


def snooze(conn, user_id: int, slot: str, now: datetime | None = None) -> datetime:
    now = now or _now()
    due = now + SNOOZE
    scheduler.schedule(conn, JOB_KIND, user_id, due, {"slot": slot, "snooze": True},
                       dedupe_key=f"rt:{user_id}:z:{slot}", expires_at=due + STALE_AFTER, now=now)
    return due


def pause(conn, user_id: int) -> None:
    save(conn, user_id, paused_at=_now())
    scheduler.cancel(conn, JOB_KIND, user_id=user_id)


def resume(conn, user_id: int, profile: dict | None) -> int:
    save(conn, user_id, paused_at=None, unanswered=0)
    return replan(conn, user_id, profile)


def touch(conn, user_id: int) -> None:
    """The user reacted to a reminder (any of its buttons)."""
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE routine_prefs SET unanswered = 0 WHERE user_id = %s AND unanswered <> 0",
                        (user_id,))
        conn.commit()
    except Exception as exc:
        error("routine_touch_failed", exc=exc, user_id=user_id)
        _rollback(conn)


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# reminder texts
# ---------------------------------------------------------------------------

PREFIX = "rt:"


def _t(key: str, locale: str, **kw) -> str:
    from lib import i18n
    return i18n.t(key, locale=locale, **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def reminder_message(conn, user_id: int, prefs: Prefs, slot: str, locale: str) -> tuple[str, dict]:
    """(text, keyboard) for one slot."""
    kind, hhmm = slot[:1], slot[2:]
    tail = [_btn(_t("routine.btn_snooze", locale), f"{PREFIX}z:{slot}"),
            _btn(_t("routine.btn_off", locale), f"{PREFIX}off:{kind}")]
    if kind == "w":
        from lib.database import get_water_target, get_water_today
        total, target = get_water_today(conn, user_id), get_water_target(conn, user_id)
        text = _t("routine.remind_water", locale, total=total, target=target)
        rows = [[_btn("+250", "water:add:250"), _btn("+500", "water:add:500")], tail]
        return text, {"inline_keyboard": rows}
    text = _t(f"routine.remind_{prefs.meal_type(hhmm)}", locale, time=hhmm)
    rows = [[_btn(_t("routine.btn_what_to_eat", locale), f"{PREFIX}eat")], tail]
    return text, {"inline_keyboard": rows}


@scheduler.handler(JOB_KIND)
def run_reminder(conn, job) -> None:
    """Send one reminder. Everything that can fail runs before the message;
    the ``routine_sent`` row is committed first, so a crash after it can
    never produce a second copy."""
    uid = job.user_id
    if not uid or not enabled(uid):
        return
    from lib.database import get_profile
    profile = get_profile(conn, uid)
    if not profile:
        return
    try:
        _deliver(conn, job, profile)
    finally:
        try:
            plan(conn, uid, profile)          # keep tomorrow's slot planned
        except Exception as exc:
            error("routine_plan_failed", exc=exc, user_id=uid)
            _rollback(conn)


def _deliver(conn, job, profile: dict) -> str:
    from lib import i18n
    from lib.database import get_water_target, get_water_today, set_blocked
    from lib.telegram_helpers import is_blocked_response, send_message

    uid = job.user_id
    if profile.get("blocked_at") or profile.get("nudge_optout"):
        return "muted"
    prefs = get(conn, uid)
    payload = job.payload or {}
    slot = str(payload.get("slot") or "")
    snoozed = bool(payload.get("snooze"))
    kind = slot[:1]
    from lib import stage_qa
    if stage_qa.active() and (kind != "m" or profile.get("onboarding_step") != "done"
                              or (profile.get("age") or 0) < 18):
        return "off"
    if prefs.paused_at or not valid_time(slot[2:]) or kind not in ("m", "w"):
        return "off"
    if (kind == "m" and not prefs.meals_on) or (kind == "w" and not prefs.water_on):
        return "off"
    if not snoozed and slot not in prefs.slots():
        return "changed"
    now = _now()
    if job.due_at and now - job.due_at > STALE_AFTER:
        return "stale"
    local = now.astimezone(_tz(profile))
    if is_night(local):
        return "night"
    locale = i18n.locale_of(profile)

    unanswered = prefs.unanswered
    if unanswered and prefs.last_sent_at and active_since(conn, uid, prefs.last_sent_at):
        unanswered = 0
    if unanswered >= PAUSE_AFTER:
        pause(conn, uid)
        if stage_qa.active():
            return "paused"
        try:
            send_message(uid, _t("routine.paused_auto", locale), reply_markup={"inline_keyboard": [[
                _btn(_t("routine.btn_resume", locale), f"{PREFIX}resume")]]})
        except Exception as exc:
            error("routine_pause_notice_failed", exc=exc, user_id=uid)
        return "paused"
    if kind == "m" and ate_since(conn, uid, now - ATE_RECENTLY):
        if unanswered != prefs.unanswered:
            save(conn, uid, unanswered=0)
        return "ate"
    if kind == "w" and get_water_today(conn, uid) >= get_water_target(conn, uid):
        return "water_done"
    day = local.date().isoformat()
    if sent_count(conn, uid, day) >= MAX_PER_DAY:
        return "cap"
    from lib import notify
    notify_kind = "meal_reminder" if kind == "m" else "water_reminder"
    gate = notify.precheck(conn, uid, notify_kind, profile)
    if gate != "ok":
        return f"notify_{gate}"
    text, markup = reminder_message(conn, uid, prefs, slot, locale)
    if not claim(conn, uid, day, slot + ("+z" if snoozed else "")):
        return "duplicate"
    save(conn, uid, unanswered=unanswered + 1, last_sent_at=now)

    try:
        def telegram():
            return send_message(uid, text, reply_markup=markup)
        if stage_qa.active():
            from lib import stage_meals
            status, resp = stage_meals.deliver(conn, uid, profile, text, telegram)
        else:
            status, resp = notify.send(conn, uid, notify_kind, profile=profile, text=text, telegram=telegram)
        if status != "sent":
            return status
        if is_blocked_response(resp):
            set_blocked(conn, uid, True)
            return "blocked"
    except Exception as exc:
        error("routine_send_failed", exc=exc, user_id=uid)
        _rollback(conn)
        return "failed"
    return "sent"


def sweep(conn, now: datetime | None = None) -> dict:
    """Midnight housekeeping: re-plan everyone with reminders on (a safety
    net for a broken chain), drop abandoned conversations and old
    ``routine_sent`` rows."""
    from lib.database import get_profile
    now = now or _now()
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE routine_prefs SET interview = NULL
               WHERE interview IS NOT NULL AND (interview_at IS NULL OR interview_at < %s)""",
            (now - INTERVIEW_TTL,))
        dropped = cur.rowcount or 0
        cur.execute("DELETE FROM routine_sent WHERE sent_at < %s", (now - timedelta(days=SENT_KEEP_DAYS),))
        pruned = cur.rowcount or 0
        cur.execute(
            """SELECT user_id FROM routine_prefs
               WHERE (meals_on OR water_on) AND paused_at IS NULL ORDER BY user_id""")
        users = [int(r[0]) for r in cur.fetchall() or []]
    conn.commit()
    planned = 0
    for uid in users:
        if not enabled(uid):
            continue
        try:
            profile = get_profile(conn, uid)
            if profile and not profile.get("blocked_at") and not profile.get("nudge_optout"):
                planned += plan(conn, uid, profile, now=now)
        except Exception as exc:
            error("routine_sweep_user_failed", exc=exc, user_id=uid)
            _rollback(conn)
    return {"users": len(users), "planned": planned, "interviews_dropped": dropped, "sent_pruned": pruned}


# ---------------------------------------------------------------------------
# the conversation
# ---------------------------------------------------------------------------

def interview_questions(profile: dict | None) -> list[str]:
    """Question keys for this user: the numbers the basic onboarding no
    longer asks (only the missing ones), then the free-text questions."""
    p = profile or {}
    out = []
    if not p.get("age"):
        out.append("age")
    if p.get("goal") in ("lose", "gain") and p.get("weight_kg") and not p.get("target_weight_kg"):
        out.append("target")
    return out + list(FREE_QUESTIONS)


def parse_number(text: str | None) -> float | None:
    m = re.fullmatch(r"\s*(\d{1,3}(?:[.,]\d)?)\s*(?:кг|kg|років|роки|рік|years|y\.?o\.?)?\.?\s*",  # noqa: i18n
                     (text or "").lower())
    return float(m.group(1).replace(",", ".")) if m else None


def target_problem(goal: str | None, weight, target: float) -> str | None:
    """``"lose"`` / ``"gain"`` when the target contradicts the goal."""
    try:
        w = float(weight)
    except (TypeError, ValueError):
        return None
    if goal == "lose" and target >= w:
        return "lose"
    if goal == "gain" and target <= w:
        return "gain"
    return None


_SUMMARY_PROMPT = """You read a user's answers from a short "tell me about yourself" interview in a food diary and return JSON only.

The answers are in the <answers> block, as JSON with the keys:
"times" (when they usually eat), "foods" (what they usually eat), "water" (how much they drink), "habits" (what gets in the way, how they want to reach their goal). A missing key means the user skipped the question.

Return exactly:
{{"meals": [{{"type": "breakfast|lunch|dinner|snack", "time": "HH:MM"}}],
  "water_ml": <number or null>,
  "facts": ["..."],
  "summary": "..."}}

Rules:
- meals: only meals the user gave a time for, 24-hour clock, rounded to 5 minutes ("about 7 pm" -> "19:00"). At most 5. If no times were given, return [].
- water_ml: how much they say they drink per day, in millilitres, or null.
- facts: up to {max_facts} short statements (each under 120 characters) in {language}, neutral third person, useful for an assistant that will suggest food: usual foods, where and how they eat, constraints (time, budget, cooking), what gets in the way, the approach they prefer. Do not repeat the meal times.
- NEVER put illnesses, diagnoses, medication, symptoms, allergies, pregnancy or any other health information into facts or the summary. Leave it out completely.
- summary: 2-4 short sentences in {language}, addressed to the user informally, restating what you understood. No advice, no numbers the user did not give.
- Use only what the user wrote. Do not invent."""


def summarize(answers: dict, language: str) -> dict | None:
    """One model call: answers → draft. None when the call or the JSON fails."""
    from lib.config import OPENAI_MODEL_TEXT
    from lib.openai_client import chat_completion
    from lib.security import untrusted_block

    free = {k: str(v)[:ANSWER_MAX_CHARS] for k, v in (answers or {}).items()
            if k in FREE_QUESTIONS and v}
    if not free:
        return None
    prompt = (_SUMMARY_PROMPT.format(language=language, max_facts=MAX_FACTS) + "\n\n"
              + untrusted_block(json.dumps(free, ensure_ascii=False), "answers", max_chars=3000))
    raw = chat_completion(
        model=OPENAI_MODEL_TEXT, max_output_tokens=700,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def build_draft(answers: dict, model_data: dict | None) -> dict:
    """Validated draft from the model output; without it (the call failed),
    only what can be read from the answers directly: the clock times."""
    from lib import memory
    data = model_data or {}
    meals = normalize_meals(data.get("meals"))
    if not meals:
        meals = meals_from_times(parse_times((answers or {}).get("times")))
    water_ml = None
    try:
        w = float(data.get("water_ml"))
        if 200 <= w <= 8000:
            water_ml = int(round(w / 50.0) * 50)
    except (TypeError, ValueError):
        pass
    facts = []
    for item in data.get("facts") if isinstance(data.get("facts"), list) else []:
        text = " ".join(str(item or "").split())[:160]
        if len(text) >= 3 and not memory.is_health_fact(text) and text not in facts:
            facts.append(text)
    summary = " ".join(str(data.get("summary") or "").split())[:600]
    if summary and memory.is_health_fact(summary):
        summary = ""
    mentioned_health = any(memory.is_health_fact(str(v)) for v in (answers or {}).values())
    return {"meals": meals, "water_ml": water_ml, "facts": facts[:MAX_FACTS],
            "summary": summary, "health_hint": mentioned_health}


def apply_draft(conn, user_id: int, draft: dict, prefs: Prefs | None = None) -> dict:
    """The user tapped "save": store the routine and the facts, drop the
    conversation. Returns ``{"meals", "water_times", "facts_added"}``."""
    from lib import memory
    prefs = prefs or get(conn, user_id)
    meals = normalize_meals(draft.get("meals")) or prefs.meals
    water_times = prefs.water_times or default_water_times(meals)
    added = 0
    for fact in draft.get("facts") or []:
        try:
            status, _ = memory.add_fact(conn, user_id, fact, source="interview")
            added += status == "added"
        except Exception as exc:
            error("routine_fact_failed", exc=exc, user_id=user_id)
            _rollback(conn)
    save(conn, user_id, meals=meals, water_times=water_times, interview=None, interviewed_at=_now())
    return {"meals": meals, "water_times": water_times, "facts_added": added}


def should_offer(conn, user_id: int) -> bool:
    """The one-off invitation: flag on, never offered, never done, and the
    user has already logged a couple of meals (value first)."""
    if not enabled(user_id):
        return False
    prefs = get(conn, user_id)
    if prefs.offered_at or prefs.interviewed_at or prefs.interview:
        return False
    return meal_count(conn, user_id) >= OFFER_AFTER_MEALS


def context_line(conn, user_id: int) -> str:
    """One line for the assistant's prompt (English, like the other blocks)."""
    try:
        prefs = get(conn, user_id)
    except Exception as exc:
        error("routine_context_failed", exc=exc, user_id=user_id)
        _rollback(conn)
        return ""
    if not prefs.meals:
        return ""
    return "Usual meal times (user-local): " + ", ".join(f"{m['type']} {m['time']}" for m in prefs.meals)


def suggest_hint(conn, user_id: int, profile: dict | None, now: datetime | None = None) -> str:
    """Directive for "what to eat?" under a reminder: which meal it is and
    what the user said they usually eat (short: the prompt keeps 200 chars)."""
    from lib import memory
    local = (now or _now()).astimezone(_tz(profile))
    hhmm = local.strftime("%H:%M")
    # At night it is a light snack, not "breakfast" (owner report 2026-12-19).
    kind = "snack" if is_night(local) else type_for_time(hhmm)
    facts: list[str] = []
    try:
        prefs = get(conn, user_id)
        near = [m for m in prefs.meals if abs(_minutes(m["time"]) - _minutes(hhmm)) <= 90]
        if near:
            kind = min(near, key=lambda m: abs(_minutes(m["time"]) - _minutes(hhmm)))["type"]
        facts = [str(f.get("text") or "") for f in memory.list_facts(conn, user_id)
                 if f.get("source") == "interview"]
    except Exception as exc:
        error("routine_hint_failed", exc=exc, user_id=user_id)
        _rollback(conn)
    hint = f"Suggest a {kind}."
    if facts:
        hint += " About the user: " + "; ".join(facts)
    return hint[:200]


# ---------------------------------------------------------------------------
# display helpers (shared with the handlers and the Mini App)
# ---------------------------------------------------------------------------

def meals_line(meals: list[dict], locale: str) -> str:
    return " · ".join(f"{_t('routine.meal.' + m['type'], locale)} {m['time']}" for m in meals)


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)


def local_day(profile: dict | None, now: datetime | None = None) -> date:
    return (now or _now()).astimezone(_tz(profile)).date()
