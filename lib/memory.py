"""Stream H: the assistant's memory (RELEASE_2_0_PLAN N5, N6, N19).

Three parts, all behind the ``memory`` feature flag:

1. **Memory window by tariff.** Premium sees the whole history, the free
   tier the last ``FREE_WINDOW_DAYS`` days (today included). This only
   limits what is shown and searched: nothing is deleted
   (``tests/test_integration.py::test_diary_history_is_never_time_limited``).
   While the ``billing`` flag is off for the user nothing can be bought, so
   there is no window (the same rule as the ``legacy`` quota tier).

2. **History tools for /ask** (``HistoryTools``). The model gets a fixed set
   of functions (``get_day``, ``search_meals``, ``period_stats`` …). Each one
   runs a parameterised query scoped to the asking user and clamped to the
   memory window; the model never writes SQL and never names a user. Entries
   older than the window are only *counted*, so the bot can say "that is in
   your history, it opens with Premium" without showing it.

3. **"What I know about you"** (``/memory``): facts the user confirmed
   (``user_memory_facts``, migration 240), plus derived items (goal,
   frequent dishes, learned dish names, the health profile when consent is
   given). Health facts are never stored here: they go through ``/health``
   and stream G's consent gate.
"""
from __future__ import annotations

import hashlib
import importlib
import re
from datetime import date, datetime, timedelta, timezone

from lib import billing, flags
from lib.log import error

FLAG = "memory"

FREE_WINDOW_DAYS = 14
MAX_RANGE_DAYS = 366          # one tool call never scans more than a year
MAX_ROWS = 30                 # rows returned by one tool call
MAX_FACTS = 50                # confirmed facts per user
FACT_MIN_CHARS = 3
FACT_MAX_CHARS = 200
MAX_PROPOSALS_PER_ANSWER = 2
PROPOSAL_TTL_HOURS = 24

KIND_FACT = "fact"
KIND_HIDDEN_DISH = "hidden_dish"
STATUS_CONFIRMED = "confirmed"
STATUS_PROPOSED = "proposed"

# Earliest date a "whole history" query starts from (meals.date is TEXT).
_EPOCH = date(2000, 1, 1)


def enabled(user_id: int | None) -> bool:
    return flags.is_enabled(FLAG, user_id)


# ---------------------------------------------------------------------------
# Memory window
# ---------------------------------------------------------------------------

def window_start(conn, user_id: int, today: date) -> date | None:
    """First date the user may see, or None for the whole history."""
    if not flags.is_enabled("billing", user_id):
        return None
    if billing.is_premium(conn, user_id):
        return None
    return today - timedelta(days=FREE_WINDOW_DAYS - 1)


# ---------------------------------------------------------------------------
# Text classifiers (no model call)
# ---------------------------------------------------------------------------

# RELEASE_2_0_PLAN §7: alarming symptoms -> see a doctor / call 103, no food
# advice. Stems, matched case-insensitively.
_ALARM_RE = re.compile(
    r"(кров(?!['’ʼ]?ян|ат)|блюв|знепритом|непритомн|втратив свідом|втратила свідом|"  # noqa: i18n
    r"анафіла|набряк горла|набрякло горло|не можу дихати|важко дихати|задиха|"  # noqa: i18n
    r"сильн\w* біл|нестерпн\w* біл|біль у грудях|болить у грудях|"  # noqa: i18n
    r"кровь(?!ян)|рвот|обморок|потерял сознан|потеряла сознан|сильн\w* бол|"  # noqa: i18n
    r"\bblood(?! (orange|sausage|pudding))|bleed|vomit|throwing up|faint|passed out|anaphyla|"
    r"can'?t breathe|trouble breathing|throat swell|severe pain|chest pain|"
    # stream F (legal/uk/disclaimer_wellbeing.md list; one detector for /ask
    # and wellbeing notes): vomiting, black stool, swelling, rash all over,
    # strong or lasting pain, more breathing / fainting wordings.
    r"вирвало|вырвало|\bрвет|кровотеч|чорн\w* кал|черн\w* кал|"  # noqa: i18n
    r"набряк\w* (губ|язик|обличч|горл)|набрякл\w* (губ|язик|обличч)|\bот[её]к|"  # noqa: i18n
    r"висип\w* по всьому|сыпь по всему|утруднен\w* дихан|тяжело дышать|не могу дышать|задыха|"  # noqa: i18n
    r"сильно бол|дуже болить|очень болит|невыносим|гостр\w* біль|остр\w* боль|"  # noqa: i18n
    r"(біль|болить)[^.!?]{0,30}не (минає|проходить)|(боль|болит)[^.!?]{0,30}не проход|"  # noqa: i18n
    r"болить (вже |уже )?(кілька|декілька|два|три|\d+) д|болит (уже )?(несколько|два|три|\d+) д|"  # noqa: i18n
    r"black stool|tarry stool|short(ness)? of breath|difficulty breathing|lost consciousness|"
    r"swollen (lips|tongue|throat|face)|hives all over|rash all over|unbearable|excruciating|"
    r"pain for (days|\d+ days))",
    re.IGNORECASE,
)

# N6: "can I have X?" asked before eating.
_CAN_I_RE = re.compile(
    r"(можна мені|чи можна|можна я|можу я з'?їсти|можу з'?їсти|можна з'?їсти|"  # noqa: i18n
    r"можно мне|можно ли|можно я|"  # noqa: i18n
    r"\bcan i (eat|have)|\bshould i (eat|have)|\bis it ok(ay)? (to eat|if i eat)|\bmay i (eat|have))",
    re.IGNORECASE,
)

# Health facts belong to /health (consent-gated), not to the memory card.
_HEALTH_RE = re.compile(
    r"(алерг|непереносим|хвороб|діабет|целіак|крона|\bсрк\b|гастрит|виразк|"  # noqa: i18n
    r"вагітн|гіпертон|щитовид|аллерг|болезн|диабет|беремен|"  # noqa: i18n
    r"allerg|intoleran|disease|diabet|celiac|coeliac|crohn|\bibs\b|"
    r"gastritis|ulcer|pregnan|blood pressure|hypertens|thyroid)",
    re.IGNORECASE,
)

# A diagnosis in the model's answer (§7: "no diagnoses").
_DIAGNOSIS_RE = re.compile(
    r"((у тебе|у вас)\W+(\w+\W+){0,2}(непереносим|алергі|хвороб|синдром|діабет|целіак)|"  # noqa: i18n
    r"\byou\s+(have|probably have|likely have|might have|may have)\s+(\w+[\s-]+){0,3}"
    r"(intolerance|allergy|disease|syndrome|ibs|diabetes|celiac))",
    re.IGNORECASE,
)


def alarm_symptoms(text: str | None) -> bool:
    return bool(text and _ALARM_RE.search(text))


def is_can_i_question(text: str | None) -> bool:
    return bool(text and _CAN_I_RE.search(text))


def is_health_fact(text: str | None) -> bool:
    return bool(text and _HEALTH_RE.search(text))


def looks_like_diagnosis(text: str | None) -> bool:
    return bool(text and _DIAGNOSIS_RE.search(text))


# ---------------------------------------------------------------------------
# Facts (user_memory_facts)
# ---------------------------------------------------------------------------

def short_hash(value: str) -> str:
    """10 hex chars identifying a text item in ``callback_data`` (64 bytes max)."""
    return hashlib.sha1((value or "").strip().lower().encode("utf-8")).hexdigest()[:10]


def _clean_fact(text: str | None) -> str:
    return " ".join((text or "").split())[:FACT_MAX_CHARS]


def list_facts(conn, user_id: int, status: str = STATUS_CONFIRMED,
               kind: str = KIND_FACT, limit: int = MAX_FACTS) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, text, source, created_at FROM user_memory_facts
               WHERE user_id = %s AND status = %s AND kind = %s
               ORDER BY id ASC LIMIT %s""",
            (user_id, status, kind, int(limit)),
        )
        rows = cur.fetchall() or []
    return [{"id": r[0], "text": r[1], "source": r[2], "created_at": r[3]} for r in rows]


def _lock_facts(cur, user_id: int) -> None:
    # One writer at a time, including when this user has no facts yet.
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (int(user_id),))


def _facts(cur, user_id: int, *, confirmed_only: bool = True) -> list[tuple[int, str]]:
    # PostgreSQL lower() under LC_CTYPE=C does not fold Ukrainian letters.
    # At most MAX_FACTS confirmed texts. Proposals are pruned before lookup.
    sql = "SELECT id, text FROM user_memory_facts WHERE user_id = %s AND kind = %s"
    args = (user_id, KIND_FACT)
    if confirmed_only:
        sql += " AND status = %s"
        args += (STATUS_CONFIRMED,)
    cur.execute(sql + " ORDER BY id", args)
    return [(fid, text.casefold()) for fid, text in cur.fetchall()]


def add_fact(conn, user_id: int, text: str, source: str = "user") -> tuple[str, int | None]:
    """Store a confirmed fact the user typed.

    Returns ``(status, id)``: ``added`` | ``duplicate`` | ``too_short`` |
    ``health`` (refused: goes to /health) | ``full``.
    """
    fact = _clean_fact(text)
    if len(fact) < FACT_MIN_CHARS:
        return "too_short", None
    if is_health_fact(fact):
        return "health", None
    with conn.cursor() as cur:
        _lock_facts(cur, user_id)
        known = _facts(cur, user_id)
        for fid, text_key in known:
            if text_key == fact.casefold():
                conn.commit()
                return "duplicate", fid
        if len(known) >= MAX_FACTS:
            conn.commit()
            return "full", None
        cur.execute(
            """INSERT INTO user_memory_facts (user_id, kind, text, status, source, confirmed_at)
               VALUES (%s, %s, %s, %s, %s, now()) RETURNING id""",
            (user_id, KIND_FACT, fact, STATUS_CONFIRMED, source[:16]),
        )
        row = cur.fetchone()
    conn.commit()
    return "added", (row[0] if row else None)


def propose_fact(conn, user_id: int, text: str) -> int | None:
    """Store a fact the assistant offered to remember, unconfirmed.

    Returns its id (for the "remember" button) or None when refused (too
    short, a health fact, already known). Drops this user's proposals older
    than ``PROPOSAL_TTL_HOURS`` on the way, so no cron is needed.
    """
    fact = _clean_fact(text)
    if len(fact) < FACT_MIN_CHARS or is_health_fact(fact):
        return None
    with conn.cursor() as cur:
        _lock_facts(cur, user_id)
        cur.execute(
            f"""DELETE FROM user_memory_facts
               WHERE user_id = %s AND status = %s
                 AND created_at < now() - interval '{int(PROPOSAL_TTL_HOURS)} hours'""",
            (user_id, STATUS_PROPOSED),
        )
        if any(key == fact.casefold() for _, key in _facts(cur, user_id, confirmed_only=False)):
            conn.commit()
            return None
        cur.execute(
            """INSERT INTO user_memory_facts (user_id, kind, text, status, source)
               VALUES (%s, %s, %s, %s, 'assistant') RETURNING id""",
            (user_id, KIND_FACT, fact, STATUS_PROPOSED),
        )
        row = cur.fetchone()
    conn.commit()
    return row[0] if row else None


def confirm_fact(conn, user_id: int, fact_id: int) -> str:
    """``confirmed`` | ``gone`` (expired / not this user's) | ``full``."""
    with conn.cursor() as cur:
        _lock_facts(cur, user_id)
        cur.execute(
            """SELECT text FROM user_memory_facts
               WHERE id = %s AND user_id = %s AND kind = %s AND status = %s
                 AND created_at > now() - %s * interval '1 hour' FOR UPDATE""",
            (int(fact_id), user_id, KIND_FACT, STATUS_PROPOSED, PROPOSAL_TTL_HOURS),
        )
        proposal = cur.fetchone()
        if not proposal:
            conn.commit()
            return "gone"
        known = _facts(cur, user_id)
        if any(key == proposal[0].casefold() for _, key in known):
            cur.execute("DELETE FROM user_memory_facts WHERE id = %s AND user_id = %s AND status = %s",
                        (int(fact_id), user_id, STATUS_PROPOSED))
            conn.commit()
            return "gone"
        if len(known) >= MAX_FACTS:
            conn.commit()
            return "full"
        cur.execute(
            """UPDATE user_memory_facts SET status = %s, confirmed_at = now()
               WHERE id = %s AND user_id = %s AND status = %s""",
            (STATUS_CONFIRMED, int(fact_id), user_id, STATUS_PROPOSED),
        )
        n = cur.rowcount or 0
    conn.commit()
    return "confirmed" if n else "gone"


def delete_fact(conn, user_id: int, fact_id: int) -> bool:
    """Delete one fact (confirmed or proposed). Only the owner's row. A
    habit note of the nightly digest is kept as ``habit_removed`` instead,
    so the digest never writes it again (lib/habits.py)."""
    from lib import habits
    with conn.cursor() as cur:
        if habits.remember_removed(cur, user_id, fact_id):
            conn.commit()
            return True
        cur.execute(
            "DELETE FROM user_memory_facts WHERE id = %s AND user_id = %s",
            (int(fact_id), user_id),
        )
        n = cur.rowcount or 0
    conn.commit()
    return n > 0


def clear(conn, user_id: int) -> int:
    """«Forget everything»: deletes every fact (confirmed or proposed) and
    takes the habit notes off the card. The notes are kept as
    ``habit_removed`` (newest ``habits.MAX_REMOVED``), so the nightly digest
    does not write the same ones back. Hidden dishes stay hidden. Returns
    how many facts and notes went."""
    from lib import habits
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_memory_facts WHERE user_id = %s AND kind = %s",
                    (user_id, KIND_FACT))
        n = cur.rowcount or 0
        cur.execute("UPDATE user_memory_facts SET kind = %s WHERE user_id = %s AND kind = %s",
                    (habits.KIND_REMOVED, user_id, habits.KIND))
        n += cur.rowcount or 0
        cur.execute(
            """DELETE FROM user_memory_facts WHERE user_id = %s AND kind = %s AND id NOT IN (
                   SELECT id FROM user_memory_facts WHERE user_id = %s AND kind = %s
                   ORDER BY id DESC LIMIT %s)""",
            (user_id, habits.KIND_REMOVED, user_id, habits.KIND_REMOVED, habits.MAX_REMOVED))
    conn.commit()
    return n


def hidden_dishes(conn, user_id: int) -> set[str]:
    return {f["text"].lower() for f in list_facts(conn, user_id, kind=KIND_HIDDEN_DISH, limit=200)}


def hide_dish(conn, user_id: int, name: str) -> None:
    name = _clean_fact(name).lower()
    if not name or name in hidden_dishes(conn, user_id):
        return
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_memory_facts (user_id, kind, text, status, source, confirmed_at)
               VALUES (%s, %s, %s, %s, 'user', now())""",
            (user_id, KIND_HIDDEN_DISH, name, STATUS_CONFIRMED),
        )
    conn.commit()


def frequent_dishes(conn, user_id: int, since: date, limit: int = 5) -> list[dict]:
    """Most logged dishes since ``since`` (≥ 2 times), minus hidden ones."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT lower(description) AS d, COUNT(*) AS n
               FROM meals
               WHERE user_id = %s AND date >= %s AND description IS NOT NULL AND description <> ''
               GROUP BY lower(description)
               HAVING COUNT(*) >= 2
               ORDER BY n DESC, d ASC
               LIMIT %s""",
            (user_id, since.isoformat(), int(limit) + 10),
        )
        rows = cur.fetchall() or []
    hidden = hidden_dishes(conn, user_id)
    out = [{"name": r[0], "count": int(r[1] or 0)} for r in rows if r[0] and r[0] not in hidden]
    return out[:limit]


def context_block(conn, user_id: int, today: date) -> str:
    """Plain-text block of what the bot knows, for the /ask system prompt.
    Empty when there is nothing. The caller wraps it as untrusted data."""
    lines: list[str] = []
    try:
        for f in list_facts(conn, user_id, limit=30):
            lines.append(f"- {f['text']}")
        for f in list_facts(conn, user_id, kind="habit", limit=8):
            lines.append(f"- noticed: {f['text']}")
    except Exception as exc:
        error("memory_facts_read_failed", exc=exc, user_id=user_id)
    try:
        dishes = frequent_dishes(conn, user_id, today - timedelta(days=30))
        if dishes:
            lines.append("- often eats: " + "; ".join(d["name"] for d in dishes))
    except Exception as exc:
        error("memory_dishes_read_failed", exc=exc, user_id=user_id)
    try:
        from lib import day_notes
        lines.extend(f"- {x}" for x in day_notes.context_lines(conn, user_id, today))
    except Exception as exc:
        error("day_notes_read_failed", exc=exc, user_id=user_id)
    from lib import about
    lines.extend(f"- {x}" for x in about.context_lines(conn, user_id))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# History tools for the /ask loop
# ---------------------------------------------------------------------------

def _num(v, nd: int = 0):
    try:
        x = float(v or 0)
    except (TypeError, ValueError):
        return 0
    return round(x) if nd == 0 else round(x, nd)


def _like_terms(query: str) -> list[str]:
    """Up to 3 ``|``-separated alternatives, each a LIKE pattern with
    ``%`` / ``_`` / ``\\`` escaped."""
    out = []
    for part in (query or "").split("|"):
        part = " ".join(part.split()).lower()[:40]
        if len(part) < 2:
            continue
        esc = part.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        out.append(f"%{esc}%")
        if len(out) == 3:
            break
    return out


def _wellbeing_reader():
    """Stream F's reader, when it is merged: ``lib.wellbeing.
    notes_for_assistant(conn, user_id, date_from: date, date_to: date)
    -> list[dict]`` (dicts with at least ``date``, ``time``, ``text``)."""
    try:
        mod = importlib.import_module("lib.wellbeing")
    except Exception:
        return None
    fn = getattr(mod, "notes_for_assistant", None)
    return fn if callable(fn) else None


_DATE_PROP = {"type": "string", "description": "YYYY-MM-DD"}


class HistoryTools:
    """Tool specs + executor for one /ask question of one user.

    ``locked_rows`` counts entries the free tier asked about but cannot see
    (older than the window); ``proposals`` lists ``(fact_id, text)`` the
    assistant offered to remember.
    """

    def __init__(self, conn, user_id: int, today: date, window_from: date | None, tz=None,
                 imported_weights: bool = False):
        """``imported_weights``: include weigh-ins from Apple Health. Only for
        our own reports and charts: they are never sent to an AI provider."""
        self.conn = conn
        self.user_id = int(user_id)
        self.today = today
        self.window_from = window_from
        self.tz = tz
        self.locked_rows = 0
        self.proposals: list[tuple[int, str]] = []
        self._weights_sql = "" if imported_weights else " AND health_day IS NULL"
        self._wellbeing = _wellbeing_reader()

    # ----- specs -----

    def specs(self) -> list[dict]:
        def fn(name, desc, props, required=()):
            return {"type": "function", "function": {
                "name": name, "description": desc,
                "parameters": {"type": "object", "properties": props,
                               "required": list(required), "additionalProperties": False},
            }}
        rng = {"date_from": _DATE_PROP, "date_to": _DATE_PROP}
        out = [
            fn("get_day", "All meals of one day with time, kcal and macros, plus day totals, water, weight and "
               "the user's own notes for the day.",
               {"date": _DATE_PROP}, ["date"]),
            fn("search_meals",
               "Find meals whose description or ingredients contain a word. Use a short word stem "
               "so all grammatical forms match; up to 3 alternatives separated by '|' (synonyms, "
               "other language). Newest first, with total count and first/last date.",
               {"query": {"type": "string"}, **rng}, ["query"]),
            fn("period_stats", "Per-day totals and averages (kcal, protein, carbs, fat, fiber) over a date range.",
               rng, ["date_from", "date_to"]),
            fn("frequent_meals", "Most often logged dishes in a date range.",
               {**rng, "limit": {"type": "integer"}}, ["date_from", "date_to"]),
            fn("weight_log", "Weight entries in a date range.", rng, ["date_from", "date_to"]),
            fn("water_log", "Water intake per day (ml) in a date range.", rng, ["date_from", "date_to"]),
            fn("day_notes", "The user's own notes for days in a date range (guests, a trip, little sleep). Read them "
               "to explain an unusual day before comparing days or weeks.", rng, ["date_from", "date_to"]),
            fn("propose_memory",
               "Offer to remember a lasting food preference or habit the user just stated "
               "(e.g. 'does not eat fish', 'cooks at home', 'breakfast at 9'). The user confirms "
               "with a button; nothing is saved before that. Never for health data (allergies, "
               "illnesses, symptoms): those go to /health.",
               {"fact": {"type": "string", "description": "short, in the user's language"}}, ["fact"]),
        ]
        if self._wellbeing:
            out.append(fn("wellbeing_log", "How the user felt (wellbeing notes) in a date range.",
                          rng, ["date_from", "date_to"]))
        return out

    # ----- dispatch -----

    def run(self, name: str, args: dict):
        handler = getattr(self, f"_t_{name}", None)
        if handler is None or (name == "wellbeing_log" and not self._wellbeing):
            return {"error": f"unknown tool {name}"}
        try:
            return handler(**{k: v for k, v in (args or {}).items() if isinstance(k, str)})
        except TypeError as exc:
            return {"error": f"bad arguments: {exc}"}
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            error("memory_tool_failed", exc=exc, user_id=self.user_id, tool=name)
            try:
                self.conn.rollback()
            except Exception:
                pass
            return {"error": "database error"}

    # ----- helpers -----

    @staticmethod
    def _parse(value, field: str) -> date:
        try:
            return date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            raise ValueError(f"{field}: use YYYY-MM-DD") from None

    def _range(self, date_from, date_to) -> tuple[date, date]:
        d_to = self._parse(date_to, "date_to") if date_to else self.today
        d_from = self._parse(date_from, "date_from") if date_from else None
        d_to = min(d_to, self.today)
        if d_from is None:
            d_from = self.window_from or _EPOCH
        if d_from > d_to:
            d_from, d_to = d_to, d_from
        return d_from, d_to

    def _split(self, d_from: date, d_to: date, counter) -> tuple[tuple[date, date] | None, dict]:
        """Clamp to the window. Returns the visible range (or None) and the
        ``locked`` part of the reply: entries before the window are counted
        with ``counter(from, to)``, never returned."""
        info: dict = {}
        if self.window_from and d_from < self.window_from:
            lock_to = min(d_to, self.window_from - timedelta(days=1))
            n = int(counter(d_from, lock_to) or 0)
            info = {"older_entries_hidden": n,
                    "visible_from": self.window_from.isoformat(),
                    "note": "free plan shows the last 14 days; older entries are kept and open with Premium"}
            self.locked_rows += n
            d_from = self.window_from
        if d_from > d_to:
            return None, info
        return (d_from, d_to), info

    def _count_meals(self, d_from: date, d_to: date, extra_sql: str = "", extra: tuple = ()) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM meals WHERE user_id = %s AND date >= %s AND date <= %s" + extra_sql,
                (self.user_id, d_from.isoformat(), d_to.isoformat(), *extra),
            )
            row = cur.fetchone()
        return int(row[0] or 0) if row else 0

    def _local_time(self, created_at) -> str | None:
        if not created_at:
            return None
        try:
            dt = created_at if isinstance(created_at, datetime) else datetime.fromisoformat(str(created_at))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if self.tz is not None:
                dt = dt.astimezone(self.tz)
            return dt.strftime("%H:%M")
        except (TypeError, ValueError):
            return None

    def _tz_sql(self) -> str:
        from lib.database import _USER_TZ_SQL
        return _USER_TZ_SQL

    # ----- tools -----

    def _t_get_day(self, date=None):  # noqa: A002 - tool argument name
        day = self._parse(date, "date")
        if day > self.today:
            return {"date": day.isoformat(), "error": "date is in the future"}
        visible, info = self._split(day, day, self._count_meals)
        reply: dict = {"date": day.isoformat(), "weekday": day.strftime("%A"), **info}
        if visible is None:
            return reply
        with self.conn.cursor() as cur:
            cur.execute(
                """SELECT meal_type, description, calories, protein_g, carbs_g, fat_g, fiber_g, created_at
                   FROM meals WHERE user_id = %s AND date = %s
                   ORDER BY created_at ASC NULLS LAST, id ASC LIMIT %s""",
                (self.user_id, day.isoformat(), MAX_ROWS),
            )
            rows = cur.fetchall() or []
        meals = [{
            "time": self._local_time(r[7]), "type": r[0], "dish": r[1],
            "kcal": _num(r[2]), "protein_g": _num(r[3], 1), "carbs_g": _num(r[4], 1),
            "fat_g": _num(r[5], 1), "fiber_g": _num(r[6], 1),
        } for r in rows]
        reply["meals"] = meals
        reply["totals"] = {k: _num(sum(float(m[k] or 0) for m in meals), 0 if k == "kcal" else 1)
                           for k in ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")}
        if not meals:
            reply["note"] = "nothing logged on this day"
        water = self._water(day, day)
        if water:
            reply["water_ml"] = water[0]["ml"]
        weights = self._weights(day, day)
        if weights:
            reply["weight_kg"] = weights[-1]["kg"]
        from lib import day_notes
        notes = day_notes.for_assistant(self.conn, self.user_id, day, day)
        if notes:
            reply["user_notes"] = [n["text"] for n in notes]
        return reply

    def _t_search_meals(self, query=None, date_from=None, date_to=None):
        terms = _like_terms(str(query or ""))
        if not terms:
            raise ValueError("query: give at least 2 letters")
        where = " AND (" + " OR ".join(
            ["description ILIKE %s ESCAPE '\\' OR ingredients ILIKE %s ESCAPE '\\'"] * len(terms)) + ")"
        params: tuple = tuple(p for t in terms for p in (t, t))
        d_from, d_to = self._range(date_from, date_to)
        visible, info = self._split(d_from, d_to,
                                    lambda a, b: self._count_meals(a, b, where, params))
        reply: dict = {"query": query, **info}
        if visible is None:
            reply["matches"] = []
            return reply
        v_from, v_to = (x.isoformat() for x in visible)
        base = "FROM meals WHERE user_id = %s AND date >= %s AND date <= %s" + where
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*), MIN(date), MAX(date) {base}",
                        (self.user_id, v_from, v_to, *params))
            agg = cur.fetchone() or (0, None, None)
            cur.execute(
                f"""SELECT date, meal_type, description, calories, protein_g, created_at {base}
                    ORDER BY date DESC, id DESC LIMIT %s""",
                (self.user_id, v_from, v_to, *params, MAX_ROWS),
            )
            rows = cur.fetchall() or []
        reply.update({
            "searched_from": v_from, "searched_to": v_to,
            "total_matches": int(agg[0] or 0), "first_date": agg[1], "last_date": agg[2],
            "matches": [{"date": r[0], "time": self._local_time(r[5]), "type": r[1], "dish": r[2],
                         "kcal": _num(r[3]), "protein_g": _num(r[4], 1)} for r in rows],
        })
        return reply

    def _cap(self, d_from: date, d_to: date) -> tuple[date, date, bool]:
        if (d_to - d_from).days + 1 > MAX_RANGE_DAYS:
            return d_to - timedelta(days=MAX_RANGE_DAYS - 1), d_to, True
        return d_from, d_to, False

    def _t_period_stats(self, date_from=None, date_to=None):
        d_from, d_to = self._range(date_from, date_to)
        visible, info = self._split(d_from, d_to, self._count_meals)
        reply: dict = {**info}
        if visible is None:
            return reply
        v_from, v_to, capped = self._cap(*visible)
        with self.conn.cursor() as cur:
            cur.execute(
                """SELECT date, SUM(calories), SUM(protein_g), SUM(carbs_g), SUM(fat_g),
                          SUM(fiber_g), COUNT(*)
                   FROM meals WHERE user_id = %s AND date >= %s AND date <= %s
                   GROUP BY date ORDER BY date ASC""",
                (self.user_id, v_from.isoformat(), v_to.isoformat()),
            )
            rows = cur.fetchall() or []
        days = [{"date": r[0], "kcal": _num(r[1]), "protein_g": _num(r[2], 1), "carbs_g": _num(r[3], 1),
                 "fat_g": _num(r[4], 1), "fiber_g": _num(r[5], 1), "meals": int(r[6] or 0)} for r in rows]
        n = len(days)
        reply.update({
            "from": v_from.isoformat(), "to": v_to.isoformat(),
            "days_in_range": (v_to - v_from).days + 1, "days_logged": n,
        })
        if capped:
            reply["note_range"] = f"range limited to the last {MAX_RANGE_DAYS} days"
        if n:
            reply["average_per_logged_day"] = {
                k: _num(sum(float(d[k]) for d in days) / n, 0 if k == "kcal" else 1)
                for k in ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")
            }
            if n <= 31:
                reply["days"] = days
        return reply

    def _t_frequent_meals(self, date_from=None, date_to=None, limit=10):
        d_from, d_to = self._range(date_from, date_to)
        visible, info = self._split(d_from, d_to, self._count_meals)
        reply: dict = {**info}
        if visible is None:
            return reply
        try:
            limit = max(1, min(int(limit or 10), 20))
        except (TypeError, ValueError):
            limit = 10
        with self.conn.cursor() as cur:
            cur.execute(
                """SELECT lower(description), COUNT(*), MAX(date), AVG(calories)
                   FROM meals WHERE user_id = %s AND date >= %s AND date <= %s
                     AND description IS NOT NULL AND description <> ''
                   GROUP BY lower(description) ORDER BY COUNT(*) DESC LIMIT %s""",
                (self.user_id, visible[0].isoformat(), visible[1].isoformat(), limit),
            )
            rows = cur.fetchall() or []
        reply["dishes"] = [{"dish": r[0], "times": int(r[1] or 0), "last_date": r[2],
                            "avg_kcal": _num(r[3])} for r in rows]
        return reply

    def _weights(self, d_from: date, d_to: date, count_only: bool = False):
        tz = self._tz_sql()
        local = "(recorded_at AT TIME ZONE COALESCE(z.etz, 'Europe/Kyiv'))::date"
        with self.conn.cursor() as cur:
            if count_only:
                cur.execute(
                    f"""WITH z AS (SELECT {tz} AS etz)
                        SELECT COUNT(*) FROM weight_history, z
                        WHERE user_id = %s AND {local} >= %s::date AND {local} <= %s::date{self._weights_sql}""",
                    (self.user_id, self.user_id, d_from.isoformat(), d_to.isoformat()),
                )
                row = cur.fetchone()
                return int(row[0] or 0) if row else 0
            cur.execute(
                f"""WITH z AS (SELECT {tz} AS etz)
                    SELECT {local}, weight_kg FROM weight_history, z
                    WHERE user_id = %s AND {local} >= %s::date AND {local} <= %s::date{self._weights_sql}
                    ORDER BY recorded_at ASC LIMIT 100""",
                (self.user_id, self.user_id, d_from.isoformat(), d_to.isoformat()),
            )
            rows = cur.fetchall() or []
        return [{"date": str(r[0]), "kg": _num(r[1], 1)} for r in rows]

    def _water(self, d_from: date, d_to: date, count_only: bool = False):
        tz = self._tz_sql()
        local = "(logged_at AT TIME ZONE COALESCE(z.etz, 'Europe/Kyiv'))::date"
        with self.conn.cursor() as cur:
            cur.execute(
                f"""WITH z AS (SELECT {tz} AS etz)
                    SELECT {local} AS d, SUM(amount_ml) FROM water_logs, z
                    WHERE user_id = %s AND {local} >= %s::date AND {local} <= %s::date
                    GROUP BY d ORDER BY d ASC LIMIT 400""",
                (self.user_id, self.user_id, d_from.isoformat(), d_to.isoformat()),
            )
            rows = cur.fetchall() or []
        if count_only:
            return len(rows)
        return [{"date": str(r[0]), "ml": int(r[1] or 0)} for r in rows]

    def _t_weight_log(self, date_from=None, date_to=None):
        d_from, d_to = self._range(date_from, date_to)
        visible, info = self._split(d_from, d_to, lambda a, b: self._weights(a, b, count_only=True))
        reply: dict = {**info}
        if visible is not None:
            reply["entries"] = self._weights(*visible)
            if not reply["entries"]:
                reply["note"] = ("no weight entries in this range; weigh-ins from Apple Health are not "
                                 "available to you, the user sees them in Progress")
        return reply

    def _t_water_log(self, date_from=None, date_to=None):
        d_from, d_to = self._range(date_from, date_to)
        visible, info = self._split(d_from, d_to, lambda a, b: self._water(a, b, count_only=True))
        reply: dict = {**info}
        if visible is not None:
            v_from, v_to, _ = self._cap(*visible)
            reply["days"] = self._water(v_from, v_to)
        return reply

    def _t_day_notes(self, date_from=None, date_to=None):
        from lib import day_notes
        d_from, d_to = self._range(date_from, date_to)
        visible, info = self._split(d_from, d_to, lambda a, b: day_notes.count(self.conn, self.user_id, a, b))
        reply: dict = {**info}
        if visible is not None:
            reply["notes"] = day_notes.for_assistant(self.conn, self.user_id, *visible)
        return reply

    def _t_wellbeing_log(self, date_from=None, date_to=None):
        d_from, d_to = self._range(date_from, date_to)
        reader = self._wellbeing
        visible, info = self._split(d_from, d_to, lambda a, b: len(reader(self.conn, self.user_id, a, b) or []))
        reply: dict = {**info}
        if visible is not None:
            reply["notes"] = list(reader(self.conn, self.user_id, *visible) or [])[:MAX_ROWS]
        return reply

    def _t_propose_memory(self, fact=None):
        if len(self.proposals) >= MAX_PROPOSALS_PER_ANSWER:
            return {"ok": False, "reason": "enough proposals for one answer"}
        text = _clean_fact(str(fact or ""))
        if is_health_fact(text):
            return {"ok": False, "reason": "health data: suggest the user add it via /health"}
        fact_id = propose_fact(self.conn, self.user_id, text)
        if not fact_id:
            return {"ok": False, "reason": "too short or already remembered"}
        self.proposals.append((fact_id, text))
        return {"ok": True, "note": "the user sees a 'remember' button under your answer; do not ask again"}
