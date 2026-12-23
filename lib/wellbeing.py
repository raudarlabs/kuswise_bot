"""Wellbeing marks and the delayed "how do you feel?" question (N3, stream F).

Behind the ``wellbeing`` flag. Storing marks also needs the ``privacy_cmds``
flag (stream G): without it the user cannot give health consent, and
without consent nothing is stored (``legal/uk/health_consent.md``).

Data (migration 220)
--------------------
``wellbeing_logs``   one mark: symptom code, optional severity 1–3, free
                     text, linked meal ids, the question it answered,
                     whether it carried a red flag. Health data: written only
                     by :func:`save_mark`, which checks
                     ``lib.privacy.has_health_consent`` itself.
``wellbeing_asks``   one sent question: which meals it covered, when it was
                     sent and answered. Drives the daily cap and "no repeat".
``wellbeing_prefs``  delay (15 / 60 / 120 min, remembered), "do not ask",
                     the assistant tone (``lib/tone.py``).

The delayed question
--------------------
The meal card (stream E) calls ``meal_card.footer`` and
``meal_card.extra_rows`` (``lib/hooks.py``) with ``(meal, profile)``. On the
first call for a saved meal this module plans the question
(:func:`plan_question`) and stores a ``wellbeing.ask`` job in
``lib/scheduler.py``; the footer says "⏰ in 1 h I'll ask how you are" and
the rows offer [15 min] [1 h] [2 h] [Don't ask] (``wb:d:<meal>:<min>``).

Rules, all here:

* default delay 1 h; a tapped delay is remembered for later meals;
* "Don't ask" is remembered (``ask_off``) and cancels the pending question;
* at most ``MAX_ASKS_PER_DAY`` questions per user-local day;
* night (``NIGHT_START_H``–``NIGHT_END_H`` local): moved to the morning if
  that is within 12 h of the meal, otherwise skipped;
* meals in a row: one pending job per user (``dedupe_key``), its meal list
  grows and it moves to "delay after the latest meal" — one question about
  all of them;
* no repeat: a question is never re-sent, a meal already asked about is
  never asked again, and after ``IGNORED_STREAK_PAUSE`` unanswered
  questions in a row automatic questions pause until the user answers or
  taps a delay. Answering later is fine: the buttons stay valid;
* meals logged more than 3 h after eating, users who declined or revoked
  health consent, and blocked users get no question.

``meal`` keys used: ``id`` (or ``meal_id``), ``eaten_at`` (N21, stream E)
or ``created_at``, ``user_id`` (if ``profile`` lacks it). A card without a
meal id (a preview before saving) gets nothing.

Safety (RELEASE_2_0_PLAN.md §7)
-------------------------------
Free text with a danger sign (blood, strong or lasting pain, vomiting,
fainting, trouble breathing, swelling) gets ``wellbeing.red_flag``: see a
doctor / call 103, no food advice. No diagnoses anywhere; observations about
patterns carry :func:`pattern_footer`.
"""
from __future__ import annotations

import html
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Optional

from lib import flags, hooks, scheduler
from lib import i18n as i18n_mod

FLAG = "wellbeing"
PRIVACY_FLAG = "privacy_cmds"
PREFIX = "wb:"
JOB_KIND = "wellbeing.ask"

# Buttons under the question, in display order, with callback codes.
BUTTON_SYMPTOMS: tuple[str, ...] = ("ok", "heavy", "bloat", "heartburn", "tired", "other")
SYMPTOM_CODE: dict[str, str] = {"ok": "k", "heavy": "h", "bloat": "b",
                                "heartburn": "r", "tired": "t", "other": "o"}
CODE_SYMPTOM: dict[str, str] = {v: k for k, v in SYMPTOM_CODE.items()}
# Free text may also be classified as one of these.
TEXT_SYMPTOMS: tuple[str, ...] = BUTTON_SYMPTOMS + ("nausea", "pain", "stool")

DELAYS_MIN: tuple[int, ...] = (15, 60, 120)
DEFAULT_DELAY_MIN = 60
MAX_ASKS_PER_DAY = 3
NIGHT_START_H = 22
NIGHT_END_H = 8
MORNING_ASK_H, MORNING_ASK_M = 9, 0
MORNING_MAX_AFTER_MEAL = timedelta(hours=12)
MAX_LATE_LOG = timedelta(hours=3)
ASK_EXPIRES_AFTER = timedelta(hours=2)
LINK_MEALS_WINDOW = timedelta(hours=4)
IGNORED_STREAK_PAUSE = 3
MIN_LEAD = timedelta(minutes=1)
NOTE_STATE = "wellbeing_note"
NOTE_MAX_CHARS = 500
TEXT_MAX_CHARS = 300          # longer messages are not treated as a note

_PLANNED = ("scheduled", "merged", "morning")


def is_enabled(user_id: Optional[int]) -> bool:
    """The feature is visible (tone, plants, question buttons)."""
    return bool(user_id) and flags.is_enabled(FLAG, user_id)


def is_active(user_id: Optional[int]) -> bool:
    """Marks can be collected: the feature and the consent mechanism
    (stream G) are both on for this user."""
    return is_enabled(user_id) and flags.is_enabled(PRIVACY_FLAG, user_id)


def _t(key: str, profile, **kw) -> str:
    return i18n_mod.t(key, locale=i18n_mod.locale_of(profile), **kw)


def _log(event: str, exc: Exception | None = None, **kw) -> None:
    try:
        from lib.log import error
        error(event, exc=exc, **kw)
    except Exception:
        pass


def _open_conn():
    from lib.database import get_conn
    return get_conn()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- text: lexicon, red flags, classification ----------

_LEXICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "data", "wellbeing_lexicon_f.json")


@lru_cache(maxsize=1)
def _lexicon() -> dict:
    with open(_LEXICON_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _join(patterns) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


@lru_cache(maxsize=None)
def lexicon_regex(name: str) -> re.Pattern:
    """One compiled alternation for a list in the lexicon (``markers``,
    ``red_flags``, ``guilt``, ``treats`` …)."""
    return _join(_lexicon()[name])


@lru_cache(maxsize=1)
def _symptom_rx() -> tuple[tuple[str, re.Pattern], ...]:
    return tuple((code, _join(pats)) for code, pats in _lexicon()["symptoms"].items())


def is_red_flag(text: str | None) -> bool:
    """A danger sign in a wellbeing text (§7). One detector for the whole
    bot: ``lib.memory.alarm_symptoms`` (stream H's /ask uses it too)."""
    if not text:
        return False
    from lib.memory import alarm_symptoms
    return alarm_symptoms(text)


def classify(text: str | None) -> str:
    """Symptom code for free text (first match in lexicon order), else
    ``other``."""
    low = (text or "").lower()
    for code, rx in _symptom_rx():
        if rx.search(low):
            return code
    return "other"


def looks_like_wellbeing(text: str | None) -> bool:
    """True when a plain message reads as "how I feel", not as food: it
    names a symptom, a wellbeing marker or a danger sign, and is short."""
    if not text or text.startswith("/") or len(text) > TEXT_MAX_CHARS:
        return False
    low = text.lower()
    if any(rx.search(low) for _, rx in _symptom_rx()):
        return True
    return bool(lexicon_regex("markers").search(low)) or is_red_flag(text)


# ---------- prefs ----------

@dataclass
class Prefs:
    delay_min: int = DEFAULT_DELAY_MIN
    ask_off: bool = False
    note_ask_id: Optional[int] = None


def get_prefs(conn, user_id: int) -> Prefs:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT ask_delay_min, ask_off, note_ask_id FROM wellbeing_prefs "
            "WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    if not row:
        return Prefs()
    delay = int(row[0]) if row[0] in DELAYS_MIN else DEFAULT_DELAY_MIN
    return Prefs(delay_min=delay, ask_off=bool(row[1]),
                 note_ask_id=int(row[2]) if row[2] else None)


def set_delay(conn, user_id: int, minutes: int) -> None:
    """Remember the chosen delay; ``0`` = do not ask."""
    off = minutes == 0
    with conn.cursor() as cur:
        if off:
            cur.execute(
                """INSERT INTO wellbeing_prefs (user_id, ask_off, updated_at)
                   VALUES (%s, TRUE, NOW())
                   ON CONFLICT (user_id) DO UPDATE SET ask_off = TRUE, updated_at = NOW()""",
                (user_id,))
        else:
            if minutes not in DELAYS_MIN:
                raise ValueError(f"bad delay {minutes}")
            cur.execute(
                """INSERT INTO wellbeing_prefs (user_id, ask_delay_min, ask_off, updated_at)
                   VALUES (%s, %s, FALSE, NOW())
                   ON CONFLICT (user_id) DO UPDATE SET ask_delay_min = EXCLUDED.ask_delay_min,
                       ask_off = FALSE, updated_at = NOW()""",
                (user_id, minutes))
    conn.commit()
    _card_memo_clear(user_id)


def set_note_ask(conn, user_id: int, ask_id: Optional[int]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO wellbeing_prefs (user_id, note_ask_id, updated_at)
               VALUES (%s, %s, NOW())
               ON CONFLICT (user_id) DO UPDATE SET note_ask_id = EXCLUDED.note_ask_id,
                   updated_at = NOW()""",
            (user_id, ask_id))
    conn.commit()


# ---------- time ----------

def _tz(profile):
    from lib.datehelpers import user_tz
    return user_tz(profile)


def parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def is_night(local: datetime) -> bool:
    return local.hour >= NIGHT_START_H or local.hour < NIGHT_END_H


def next_morning(local: datetime) -> datetime:
    """The morning ask time after a night-time ``local`` (aware, local tz)."""
    day = local.date()
    if local.hour >= NIGHT_START_H:
        day = day + timedelta(days=1)
    return datetime(day.year, day.month, day.day, MORNING_ASK_H, MORNING_ASK_M,
                    tzinfo=local.tzinfo)


def day_bounds(local: datetime) -> tuple[datetime, datetime]:
    start = datetime(local.year, local.month, local.day, tzinfo=local.tzinfo)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def delay_label(minutes: int, profile) -> str:
    return _t(f"wellbeing.delay.{minutes}", profile)


def _hhmm(dt: datetime, profile) -> str:
    return dt.astimezone(_tz(profile)).strftime("%H:%M")


# ---------- asks (questions sent) ----------

def asks_on_day(conn, user_id: int, local: datetime) -> int:
    start, end = day_bounds(local)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM wellbeing_asks "
            "WHERE user_id = %s AND asked_at >= %s AND asked_at < %s",
            (user_id, start, end))
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def ignored_streak(conn, user_id: int) -> bool:
    """The last ``IGNORED_STREAK_PAUSE`` questions all went unanswered."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT answered_at FROM wellbeing_asks WHERE user_id = %s "
            "ORDER BY asked_at DESC LIMIT %s", (user_id, IGNORED_STREAK_PAUSE))
        rows = cur.fetchall()
    return len(rows) >= IGNORED_STREAK_PAUSE and all(r[0] is None for r in rows)


def asked_meal_ids(conn, user_id: int, meal_ids: list[int]) -> set[int]:
    """Which of ``meal_ids`` some earlier question already covered."""
    if not meal_ids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT m FROM wellbeing_asks, unnest(meal_ids) AS m "
            "WHERE user_id = %s AND meal_ids && %s::bigint[]",
            (user_id, list(meal_ids)))
        rows = cur.fetchall()
    wanted = set(meal_ids)
    return {int(r[0]) for r in rows if r and r[0] is not None and int(r[0]) in wanted}


def create_ask(conn, user_id: int, meal_ids: list[int]) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO wellbeing_asks (user_id, meal_ids) VALUES (%s, %s) RETURNING id",
            (user_id, list(meal_ids)))
        ask_id = int(cur.fetchone()[0])
    conn.commit()
    return ask_id


def get_ask(conn, user_id: int, ask_id: int) -> Optional[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, meal_ids, asked_at, answered_at FROM wellbeing_asks "
            "WHERE id = %s AND user_id = %s", (ask_id, user_id))
        row = cur.fetchone()
    if not row:
        return None
    return {"id": int(row[0]), "meal_ids": [int(x) for x in (row[1] or [])],
            "asked_at": row[2], "answered_at": row[3]}


def _mark_answered(cur, user_id: int, ask_id: int) -> None:
    cur.execute(
        "UPDATE wellbeing_asks SET answered_at = COALESCE(answered_at, NOW()) "
        "WHERE id = %s AND user_id = %s", (ask_id, user_id))


# ---------- marks ----------

def save_mark(conn, user_id: int, symptom: str, *, meal_ids: list[int] | None = None,
              ask_id: Optional[int] = None, note: Optional[str] = None,
              source: str = "button", severity: Optional[int] = None,
              red_flag: bool = False) -> Optional[int]:
    """Store one wellbeing mark; returns its id, or None without health
    consent (nothing is written then). Tapping the same symptom twice under
    one question returns the existing mark."""
    from lib.privacy import has_health_consent
    if not has_health_consent(conn, user_id):
        return None
    if symptom not in TEXT_SYMPTOMS:
        symptom = "other"
    if severity is not None and severity not in (1, 2, 3):
        severity = None
    with conn.cursor() as cur:
        # A check-in opened from an app push has no Telegram callback ID.
        # Match only this account's latest unanswered question for these meals.
        if source == "app" and ask_id is None and meal_ids:
            cur.execute("SELECT id FROM wellbeing_asks WHERE user_id=%s AND answered_at IS NULL "
                        "AND asked_at >= now() - interval '4 hours' AND meal_ids && %s::bigint[] "
                        "ORDER BY asked_at DESC, id DESC LIMIT 1", (user_id, list(meal_ids)))
            match = cur.fetchone()
            if match:
                ask_id = int(match[0])
        if ask_id is not None and note is None:
            cur.execute(
                "SELECT id FROM wellbeing_logs WHERE user_id = %s AND ask_id = %s "
                "AND symptom = %s AND note IS NULL LIMIT 1", (user_id, ask_id, symptom))
            row = cur.fetchone()
            if row:
                return int(row[0])
        cur.execute(
            """INSERT INTO wellbeing_logs
                   (user_id, symptom, severity, note, meal_ids, ask_id, source, red_flag)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (user_id, symptom, severity, (note or None) and note[:NOTE_MAX_CHARS],
             list(meal_ids or []), ask_id, source, bool(red_flag)))
        log_id = int(cur.fetchone()[0])
        if ask_id is not None:
            _mark_answered(cur, user_id, ask_id)
    conn.commit()
    return log_id


def set_severity(conn, user_id: int, log_id: int, severity: int) -> bool:
    from lib.privacy import has_health_consent
    if severity not in (1, 2, 3) or not has_health_consent(conn, user_id):
        return False
    with conn.cursor() as cur:
        cur.execute("UPDATE wellbeing_logs SET severity = %s WHERE id = %s AND user_id = %s",
                    (severity, log_id, user_id))
        ok = (cur.rowcount or 0) > 0
    conn.commit()
    return ok


def day_marks(conn, user_id: int, day: str, profile) -> list[dict]:
    """Every mark of the user-local ``day``, newest first (the app lists them to correct)."""
    d = datetime.fromisoformat(day)
    start, end = day_bounds(datetime(d.year, d.month, d.day, tzinfo=_tz(profile)))
    with conn.cursor() as cur:
        cur.execute("SELECT id, symptom, severity, note, felt_at FROM wellbeing_logs WHERE user_id = %s "
                    "AND felt_at >= %s AND felt_at < %s ORDER BY felt_at DESC, id DESC LIMIT 50",
                    (user_id, start, end))
        return [{"id": int(r[0]), "symptom": r[1], "severity": r[2], "note": r[3],
                 "time": _hhmm(parse_time(r[4]), profile)} for r in cur.fetchall()]


def edit_mark(conn, user_id: int, log_id: int, symptom: str, severity: Optional[int],
              note: Optional[str], red_flag: bool = False) -> bool:
    """Correct a mark. Its time, meals and question stay."""
    from lib.privacy import has_health_consent
    if symptom not in TEXT_SYMPTOMS or severity not in (None, 1, 2, 3) or not has_health_consent(conn, user_id):
        return False
    with conn.cursor() as cur:
        cur.execute("UPDATE wellbeing_logs SET symptom = %s, severity = %s, note = %s, red_flag = %s "
                    "WHERE id = %s AND user_id = %s",
                    (symptom, severity, (note or None) and note[:NOTE_MAX_CHARS], bool(red_flag), log_id, user_id))
        ok = (cur.rowcount or 0) > 0
    conn.commit()
    return ok


def delete_mark(conn, user_id: int, log_id: int) -> bool:
    """Remove a mark. Its question stays answered, so it is not asked again."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM wellbeing_logs WHERE id = %s AND user_id = %s", (log_id, user_id))
        ok = (cur.rowcount or 0) > 0
    conn.commit()
    return ok


def symptoms_for_ask(conn, user_id: int, ask_id: int) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symptom FROM wellbeing_logs WHERE user_id = %s AND ask_id = %s",
                    (user_id, ask_id))
        return {r[0] for r in cur.fetchall()}


def recent_meal_ids(conn, user_id: int, now: Optional[datetime] = None) -> list[int]:
    """Meals logged in the last ``LINK_MEALS_WINDOW`` (a free-text note is
    linked to them)."""
    since = ((now or _now()) - LINK_MEALS_WINDOW).isoformat()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM meals WHERE user_id = %s AND created_at >= %s "
            "ORDER BY id DESC LIMIT 5", (user_id, since))
        return [int(r[0]) for r in cur.fetchall()]


def meal_time(conn, user_id: int, meal_id: int) -> Optional[datetime]:
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(eaten_at, created_at) FROM meals "
                    "WHERE id = %s AND user_id = %s", (meal_id, user_id))
        row = cur.fetchone()
    return parse_time(row[0]) if row else None


def day_symptoms(conn, user_id: int, day: str, profile) -> list[tuple[str, int]]:
    """(symptom, count) marked on the user-local ``day``."""
    d = datetime.fromisoformat(day)
    start, end = day_bounds(datetime(d.year, d.month, d.day, tzinfo=_tz(profile)))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symptom, COUNT(*) FROM wellbeing_logs WHERE user_id = %s "
            "AND felt_at >= %s AND felt_at < %s GROUP BY symptom ORDER BY COUNT(*) DESC",
            (user_id, start, end))
        return [(r[0], int(r[1])) for r in cur.fetchall()]


# ---------- planning the question ----------

@dataclass
class Plan:
    state: str                      # scheduled | merged | morning | off | none
    reason: str = ""                # why "none": consent, late, asked, paused, night, limit
    due_at: Optional[datetime] = None
    delay_min: int = DEFAULT_DELAY_MIN
    meal_ids: list[int] = field(default_factory=list)

    @property
    def planned(self) -> bool:
        return self.state in _PLANNED


def plan_question(conn, user_id: int, meal_id: int, eaten_at: Optional[datetime],
                  profile: dict | None, *, now: Optional[datetime] = None,
                  delay_min: Optional[int] = None, explicit: bool = False) -> Plan:
    """Decide whether / when to ask about ``meal_id`` and store the job.

    ``delay_min`` and ``explicit`` come from a tapped delay button: the
    chosen delay wins over the remembered one, and a pause after ignored
    questions is lifted. Idempotent for a card shown twice: a meal already in
    the pending job keeps the job as it is, unless its ``eaten_at`` changed
    (stream E's "when did you eat?", N21): then the job is re-timed, or the
    meal leaves it when it now counts as logged too late.
    """
    from lib.privacy import STATUS_DECLINED, STATUS_REVOKED, consent_status

    now = now or _now()
    eaten_at = eaten_at or now
    prefs = get_prefs(conn, user_id)
    if delay_min is None:
        if prefs.ask_off:
            return Plan("off")
        delay_min = prefs.delay_min
    if consent_status(conn, user_id) in (STATUS_DECLINED, STATUS_REVOKED):
        return Plan("none", "consent", delay_min=delay_min)
    if asked_meal_ids(conn, user_id, [meal_id]):
        return Plan("none", "asked", delay_min=delay_min)

    pend_jobs = scheduler.pending(conn, user_id, JOB_KIND)
    from lib import stage_qa
    if stage_qa.active():
        # Legacy staging jobs never had a wake-up. Do not merge old meals
        # into the first newly scheduled follow-up after enabling delivery.
        pend_jobs = [j for j in pend_jobs if (j.payload or {}).get("stage_followup")
                     and j.due_at >= now - timedelta(minutes=5)]
    pend = pend_jobs[0] if pend_jobs else None
    payload = (pend.payload or {}) if pend else {}
    pend_ids = [int(x) for x in (payload.get("meal_ids") or [])]
    eaten_map = {str(k): v for k, v in (payload.get("eaten") or {}).items()}
    retimed = False
    if pend and meal_id in pend_ids and not explicit:
        stored = parse_time(eaten_map.get(str(meal_id)))
        if stored is None or abs(stored - eaten_at) <= timedelta(minutes=1):
            state = "morning" if payload.get("morning") else (
                "merged" if len(pend_ids) > 1 else "scheduled")
            return Plan(state, due_at=pend.due_at, delay_min=delay_min, meal_ids=pend_ids)
        retimed = True
    if now - eaten_at > MAX_LATE_LOG:
        if retimed:
            _drop_meal(conn, user_id, pend, meal_id, now)
        return Plan("none", "late", delay_min=delay_min)
    if not explicit and pend is None and ignored_streak(conn, user_id):
        return Plan("none", "paused", delay_min=delay_min)

    ids = sorted(set(pend_ids) | {int(meal_id)})
    eaten_map = {k: v for k, v in eaten_map.items() if k.isdigit() and int(k) in ids}
    eaten_map[str(meal_id)] = eaten_at.isoformat()
    times = [t for t in (parse_time(v) for v in eaten_map.values()) if t]
    legacy = parse_time(payload.get("eaten_at")) if pend and len(eaten_map) < len(ids) else None
    latest = max(times + ([legacy] if legacy and not retimed else []))
    due = max(latest + timedelta(minutes=delay_min), now + MIN_LEAD)
    morning = False
    if pend and not explicit and not retimed and pend.due_at and pend.due_at > due:
        # The pending question is later anyway (e.g. already moved to the
        # morning): the new meal joins it.
        due = pend.due_at
        morning = bool((pend.payload or {}).get("morning"))
    local_due = due.astimezone(_tz(profile))
    if is_night(local_due):
        candidate = next_morning(local_due)
        if candidate - latest > MORNING_MAX_AFTER_MEAL:
            if retimed:
                _drop_meal(conn, user_id, pend, meal_id, now)
            return Plan("none", "night", delay_min=delay_min)
        due, morning = candidate.astimezone(timezone.utc), True
        local_due = candidate
    if asks_on_day(conn, user_id, local_due) >= MAX_ASKS_PER_DAY:
        return Plan("none", "limit", delay_min=delay_min)

    scheduler.schedule(
        conn, JOB_KIND, user_id, due,
        {"meal_ids": ids, "eaten_at": latest.isoformat(), "eaten": eaten_map,
         "morning": morning, **({"stage_followup": True} if stage_qa.active() else {})},
        dedupe_key=f"wb:{user_id}", expires_at=due + ASK_EXPIRES_AFTER, now=now)
    state = "morning" if morning else ("merged" if len(ids) > 1 else "scheduled")
    return Plan(state, due_at=due, delay_min=delay_min, meal_ids=ids)


def _drop_meal(conn, user_id: int, pend, meal_id: int, now: datetime) -> None:
    """Take ``meal_id`` out of the pending question (its time moved too far
    back); cancel the question if it was the only meal."""
    payload = dict(pend.payload or {})
    ids = [int(x) for x in (payload.get("meal_ids") or []) if int(x) != meal_id]
    if not ids:
        scheduler.cancel(conn, JOB_KIND, user_id=user_id, dedupe_key=f"wb:{user_id}")
        return
    payload["meal_ids"] = ids
    payload["eaten"] = {k: v for k, v in (payload.get("eaten") or {}).items() if k != str(meal_id)}
    scheduler.schedule(conn, JOB_KIND, user_id, pend.due_at, payload,
                       dedupe_key=f"wb:{user_id}", expires_at=pend.expires_at, now=now)


# ---------- meal card hooks (stream E calls them) ----------

_CARD_MEMO_TTL_S = 120.0
_CARD_MEMO_MAX = 256
_card_memo: dict[tuple[int, int, str], tuple[Plan, float]] = {}


def _card_memo_clear(user_id: Optional[int] = None) -> None:
    if user_id is None:
        _card_memo.clear()
        return
    for key in [k for k in _card_memo if k[0] == user_id]:
        _card_memo.pop(key, None)


def _meal_ids_of(meal: dict | None, profile: dict | None) -> tuple[Optional[int], Optional[int]]:
    meal = meal or {}
    uid = (profile or {}).get("user_id") or meal.get("user_id")
    mid = meal.get("id") or meal.get("meal_id")
    try:
        return (int(uid) if uid else None), (int(mid) if mid else None)
    except (TypeError, ValueError):
        return None, None


def card_plan(meal: dict | None, profile: dict | None, conn=None) -> Optional[Plan]:
    """Plan for a meal card, computed once per (user, meal) and shared by
    the footer and the rows. Opens its own connection when ``conn`` is not
    given (the hook contract passes none)."""
    uid, mid = _meal_ids_of(meal, profile)
    if not uid or not mid or not is_active(uid):
        return None
    eaten = parse_time((meal or {}).get("eaten_at")) or parse_time((meal or {}).get("created_at"))
    key = (uid, mid, eaten.isoformat() if eaten else "")
    hit = _card_memo.get(key)
    if hit and time.monotonic() - hit[1] < _CARD_MEMO_TTL_S:
        return hit[0]
    own = conn is None
    try:
        if own:
            conn = _open_conn()
        plan = plan_question(conn, uid, mid, eaten, profile)
    except Exception as exc:
        _log("wellbeing_card_plan_failed", exc, user_id=uid)
        try:
            if conn is not None:
                conn.rollback()
        except Exception:
            pass
        return None
    finally:
        if own and conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    if len(_card_memo) >= _CARD_MEMO_MAX:
        _card_memo.clear()
    _card_memo[key] = (plan, time.monotonic())
    return plan


def footer_text(plan: Optional[Plan], profile, now: Optional[datetime] = None) -> Optional[str]:
    if plan is None or not plan.planned or plan.due_at is None:
        return None
    if plan.state == "morning":
        return _t("wellbeing.card_footer_morning", profile)
    if plan.state == "merged":
        return _t("wellbeing.card_footer_merged", profile, time=_hhmm(plan.due_at, profile))
    left = plan.due_at - (now or _now())
    if abs(left - timedelta(minutes=plan.delay_min)) <= timedelta(minutes=5):
        return _t("wellbeing.card_footer", profile, delay=delay_label(plan.delay_min, profile))
    return _t("wellbeing.card_footer_at", profile, time=_hhmm(plan.due_at, profile))


def delay_row(meal_id: int, profile, current: Optional[int]) -> list[dict]:
    """[15 min] [1 h] [2 h] [Don't ask]; ``current`` (0 = off) gets ✓."""
    row = []
    for m in DELAYS_MIN + (0,):
        text = delay_label(m, profile) if m else _t("wellbeing.btn_dont_ask", profile)
        if current is not None and m == current:
            text = f"✓ {text}"
        row.append({"text": text, "callback_data": f"{PREFIX}d:{meal_id}:{m}"})
    return row


def card_footer(meal: dict, profile: dict) -> Optional[str]:
    """``meal_card.footer`` provider."""
    return footer_text(card_plan(meal, profile), profile)


def card_rows(meal: dict, profile: dict) -> Optional[list[list[dict]]]:
    """``meal_card.extra_rows`` provider."""
    plan = card_plan(meal, profile)
    if plan is None or not plan.planned:
        return None
    _, mid = _meal_ids_of(meal, profile)
    return [delay_row(mid, profile, plan.delay_min)]


# ---------- the question (scheduler job) ----------

def question_keyboard(ask_id: int, profile, chosen: set[str] | None = None) -> list[list[dict]]:
    chosen = chosen or set()
    rows, row = [], []
    for sym in BUTTON_SYMPTOMS:
        text = _t(f"wellbeing.btn.{sym}", profile)
        if sym in chosen:
            text = f"✓ {text}"
        row.append({"text": text, "callback_data": f"{PREFIX}m:{ask_id}:{SYMPTOM_CODE[sym]}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def severity_row(log_id: int, profile) -> list[dict]:
    return [{"text": _t(f"wellbeing.severity.{n}", profile),
             "callback_data": f"{PREFIX}v:{log_id}:{n}"} for n in (1, 2, 3)]


def _dish_list(meals: list[tuple], profile) -> str:
    names = []
    for _, description, meal_type in meals[:3]:
        name = (description or "").strip() or (meal_type or "")
        if name:
            names.append(html.escape(name[:40]))
    return ", ".join(names)


def question_text(meals: list[tuple], profile, morning: bool) -> str:
    dishes = _dish_list(meals, profile)
    key = "wellbeing.ask_morning" if morning else "wellbeing.ask"
    text = _t(key, profile)
    if dishes:
        text += "\n<i>" + dishes + "</i>"
    return text + "\n\n" + _t("wellbeing.ask_hint", profile)


def push_text(meals: list[tuple], profile, morning: bool) -> str:
    """The question as one plain line for a push: the question and the dishes."""
    from lib.telegram_helpers import html_to_plain
    key = "wellbeing.ask_morning" if morning else "wellbeing.ask"
    text = html_to_plain(_t(key, profile)).strip()
    dishes = html_to_plain(_dish_list(meals, profile))
    return f"{text} {dishes}".strip() if dishes else text


def plan_after_app_save(conn, user_id: int, meal_id: int) -> None:
    """A meal saved outside the chat card (the app: quick log, a confirmed or
    auto-saved draft, eat again, barcode, menu): plan the question as the
    chat card does. Never raises; ``plan_question`` keeps a meal that is
    already in the pending question as it is."""
    try:
        if not user_id or not meal_id or not is_active(user_id):
            return
        from lib import diary
        from lib.database import get_profile
        meal = diary.get_meal(conn, int(meal_id), int(user_id)) or {}
        eaten = parse_time(meal.get("eaten_at")) or parse_time(meal.get("created_at"))
        plan_question(conn, int(user_id), int(meal_id), eaten, get_profile(conn, int(user_id)) or {})
    except Exception as exc:
        _log("wellbeing_app_plan_failed", exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass


def _send(user_id: int, text: str, reply_markup: dict | None = None) -> dict:
    from lib.telegram_helpers import send_message
    return send_message(user_id, text, reply_markup=reply_markup)


@scheduler.handler(JOB_KIND)
def run_ask(conn, job) -> None:
    """Send the delayed question. Every early return happens before any
    message goes out; the ask row is stored before sending so a crash after
    it can never produce a second question."""
    from lib.database import get_profile, set_blocked
    from lib.privacy import STATUS_DECLINED, STATUS_REVOKED, consent_status
    from lib.telegram_helpers import is_blocked_response

    uid = job.user_id
    if not uid or not is_active(uid):
        return
    profile = get_profile(conn, uid)
    if not profile or profile.get("blocked_at"):
        return
    if get_prefs(conn, uid).ask_off:
        return
    if consent_status(conn, uid) in (STATUS_DECLINED, STATUS_REVOKED):
        return
    payload = job.payload or {}
    ids = [int(x) for x in (payload.get("meal_ids") or [])]
    ids = [i for i in ids if i not in asked_meal_ids(conn, uid, ids)]
    if not ids:
        return
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, description, meal_type FROM meals "
            "WHERE user_id = %s AND id = ANY(%s) ORDER BY id", (uid, ids))
        meals = cur.fetchall()
    if not meals:
        return
    now = _now()
    local = now.astimezone(_tz(profile))
    morning = bool(payload.get("morning"))
    if is_night(local):
        # The wake-up came late (hourly sweep): move to the morning, once.
        eaten = parse_time(payload.get("eaten_at")) or now
        candidate = next_morning(local)
        if not morning and candidate - eaten <= MORNING_MAX_AFTER_MEAL:
            due = candidate.astimezone(timezone.utc)
            scheduler.schedule(conn, JOB_KIND, uid, due,
                               {**payload, "meal_ids": ids, "morning": True},
                               dedupe_key=f"wb:{uid}", expires_at=due + ASK_EXPIRES_AFTER)
        return
    if asks_on_day(conn, uid, local) >= MAX_ASKS_PER_DAY:
        return
    from lib import notify
    if notify.precheck(conn, uid, "wellbeing", profile) != "ok":
        return
    meal_ids = [int(m[0]) for m in meals]
    from lib import stage_qa
    if stage_qa.active():
        from lib import push, stage_meals
        if (not payload.get("stage_followup") or not stage_meals.authorized()
                or not (push.has_device(conn, uid) or (uid > 0 and stage_qa.has_test_settings(conn, uid)))):
            return
    ask_id = create_ask(conn, uid, meal_ids)
    # With the iPhone app the question comes as a push that opens the app's
    # wellbeing screen (/add/mood, answered with wellbeing_add); otherwise in
    # the chat with this ask's buttons. An app-only account (no Telegram) can
    # only get the push.
    def telegram():
        return _send(uid, question_text(meals, profile, morning),
                     {"inline_keyboard": question_keyboard(ask_id, profile)})

    if stage_qa.active():
        text = push_text(meals, profile, morning)
        _, resp = stage_meals.deliver(conn, uid, profile, text, telegram, kind="wellbeing")
    else:
        _, resp = notify.send(conn, uid, "wellbeing", profile=profile,
                              push_body=push_text(meals, profile, morning), telegram=telegram)
    if resp is None:
        return
    if is_blocked_response(resp):
        try:
            set_blocked(conn, uid, True)
        except Exception:
            conn.rollback()
        return
    msg_id = ((resp or {}).get("result") or {}).get("message_id") if isinstance(resp, dict) else None
    if msg_id:
        with conn.cursor() as cur:
            cur.execute("UPDATE wellbeing_asks SET message_id = %s WHERE id = %s",
                        (int(msg_id), ask_id))
        conn.commit()


# ---------- reader for the assistant (stream H's /ask tool) ----------

ASSISTANT_NOTES_MAX = 200


def notes_for_assistant(conn, user_id: int, date_from, date_to) -> list[dict]:
    """Wellbeing marks between two user-local dates (inclusive), oldest
    first, for /ask's ``wellbeing_log`` tool. Empty without health consent
    (the data is not ours to read then). Keys: ``date``, ``time``,
    ``symptom``, ``text``, ``severity`` (1–3 or None), ``meal_ids``,
    ``red_flag``."""
    from lib.privacy import has_health_consent
    if not user_id or not has_health_consent(conn, user_id):
        return []
    from lib.database import get_profile
    profile = get_profile(conn, user_id) or {}
    tz = _tz(profile)
    start = datetime(date_from.year, date_from.month, date_from.day, tzinfo=tz)
    end = datetime(date_to.year, date_to.month, date_to.day, tzinfo=tz) + timedelta(days=1)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT felt_at, symptom, severity, note, meal_ids, red_flag FROM wellbeing_logs "
            "WHERE user_id = %s AND felt_at >= %s AND felt_at < %s "
            "ORDER BY felt_at LIMIT %s",
            (user_id, start.astimezone(timezone.utc), end.astimezone(timezone.utc),
             ASSISTANT_NOTES_MAX))
        rows = cur.fetchall()
    out = []
    for felt_at, symptom, severity, note, meal_ids, red_flag in rows:
        felt = parse_time(felt_at)
        local = felt.astimezone(tz) if felt else None
        label = symptom_label(symptom, profile)
        out.append({
            "date": local.date().isoformat() if local else "",
            "time": local.strftime("%H:%M") if local else "",
            "symptom": symptom,
            "text": f"{label}: {note}" if note else label,
            "severity": int(severity) if severity else None,
            "meal_ids": [int(x) for x in (meal_ids or [])],
            "red_flag": bool(red_flag),
        })
    return out


# ---------- texts for other streams ----------

def pattern_footer(profile) -> str:
    """Caption under any observed pattern (stream I): "an observation, not a
    conclusion; discuss with a doctor" (legal/uk/disclaimer_wellbeing.md)."""
    return _t("wellbeing.pattern_footer", profile)


def disclaimer(profile) -> str:
    """Shown once when the user picks the "what doesn't suit me" goal
    (stream E onboarding), before the consent prompt."""
    return _t("wellbeing.disclaimer", profile)


def red_flag_text(profile, saved: bool) -> str:
    return _t("wellbeing.red_flag" if saved else "wellbeing.red_flag_unsaved", profile)


def symptom_label(symptom: str, profile) -> str:
    return _t(f"wellbeing.sym.{symptom}", profile)


# ---------- evening summary (summary.sections) ----------

def summary_section(user_id: int, day: str, profile: dict) -> Optional[str]:
    """Plants of the week (N22) and today's wellbeing marks, one line each."""
    if not is_enabled(user_id):
        return None
    from lib import plants
    lines: list[str] = []
    conn = None
    try:
        conn = _open_conn()
        line = plants.summary_line(conn, user_id, day, profile)
        if line:
            lines.append(line)
        if is_active(user_id):
            from lib.privacy import has_health_consent
            if has_health_consent(conn, user_id):
                marks = day_symptoms(conn, user_id, day, profile)
                if marks:
                    names = ", ".join(symptom_label(s, profile) for s, _ in marks)
                    lines.append(_t("wellbeing.summary_line", profile, symptoms=names))
    except Exception as exc:
        _log("wellbeing_summary_section_failed", exc, user_id=user_id)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return "\n".join(lines) or None


# ---------- registration ----------

hooks.register("meal_card.footer", card_footer)
# 19.12.2026 (owner): the delay row left the meal card, people read it as
# being about the meal. The delay and "don't ask" live in the settings
# screen (/profile → wellbeing, the app's settings); the card keeps the
# footer line. ``card_rows`` stays for callers that want the row.
hooks.register("summary.sections", summary_section)
