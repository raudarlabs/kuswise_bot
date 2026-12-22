"""Meal drafts: a meal is shown first and saved on "Save".

The owner's request (19.12.2026): saving at once made fixing a wrong guess
awkward, and nobody was asked about oil or sauces. Spec:
side-session-notes/…/meal-draft-flow.md.

* A photo, text or voice becomes a draft (table ``meal_drafts``, migration
  201). It is not in ``meals``, so nothing counts it.
* The model chooses at most two questions that change the numbers
  (``asks`` in the analysis: oil, dressing, sugar, portion…), each answer
  with its own amounts for this dish. :func:`clean_asks` checks them.
* A draft is saved by "Save", 10 minutes after its last change (a
  scheduler job, ``AUTOSAVE_KIND``), or when the next meal arrives.
* quick logging (``diary_prefs.quick_log``) keeps the old flow.

Telegram I/O is in lib/handlers/diary.py; the app's actions in
lib/app_api.py. Draft ids are shown to the app as negative meal ids.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from lib import scheduler

AUTOSAVE_MIN = 10
AUTOSAVE_KIND = "meal_drafts.autosave"
KEEP_SAVED_DAYS = 2
MAX_ASKS = 2
MAX_OPTIONS = 4
QUESTION_MAX = 80
LABEL_MAX = 24
ID_MAX = 24
ADD_KCAL_MAX = 800
ADD_GRAMS_MAX = 400
SCALE_MIN, SCALE_MAX = 0.5, 2.0
_NUTRIENTS = ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g")
_ID_RE = re.compile(r"[^a-z0-9_]+")

# Text that adds to or trims an open draft rather than describing a new
# meal: "one more slice", "no mayo", "plus coffee", "add cheese".
_ADDITION_RE = re.compile(
    r"^\s*(і\s+|а\s+)?(ще|ще\s+й|плюс|додай|додати|додав|додала|без|забери|прибери"  # noqa: i18n
    r"|also|plus|add|and\s+also|without|no\s+more|remove)\b",
    re.IGNORECASE,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------- settings --

def quick_log(conn, user_id: int) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT quick_log FROM diary_prefs WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
    except Exception:
        conn.rollback()
        return False
    return bool(row and row[0])


def set_quick_log(conn, user_id: int, on: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO diary_prefs (user_id, quick_log, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (user_id) DO UPDATE SET quick_log = EXCLUDED.quick_log, "
            "updated_at = EXCLUDED.updated_at",
            (user_id, bool(on), _now().isoformat(), _now().isoformat()))
    conn.commit()


def active(conn, user_id: int) -> bool:
    """Drafts for this user: the new diary, quick logging off."""
    from lib import diary
    return diary.enabled(user_id) and not quick_log(conn, user_id)


def looks_like_addition(text: str) -> bool:
    s = (text or "").strip()
    return bool(s) and len(s) <= 200 and not s.startswith("/") and bool(_ADDITION_RE.search(s))


# ------------------------------------------------------------------ asks --

def _num(value, lo: float, hi: float) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v) or not lo <= v <= hi:
        return None
    return v


def _text(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _clean_id(value, fallback: str) -> str:
    s = _ID_RE.sub("_", str(value or "").lower()).strip("_")[:ID_MAX]
    return s or fallback


def clean_option(raw: Any, idx: int) -> dict | None:
    if not isinstance(raw, dict):
        return None
    label = _text(raw.get("label"), LABEL_MAX)
    if not label:
        return None
    opt: dict = {"id": _clean_id(raw.get("id"), f"o{idx}"), "label": label}
    scale = _num(raw.get("scale"), SCALE_MIN, SCALE_MAX) if raw.get("scale") is not None else None
    if scale is not None and abs(scale - 1.0) >= 0.05:
        opt["scale"] = round(scale, 2)
        return opt
    kcal = _num(raw.get("calories"), 0, ADD_KCAL_MAX)
    if kcal:
        grams = _num(raw.get("grams"), 0, ADD_GRAMS_MAX) or 0
        add = {"calories": round(kcal), "grams": round(grams)}
        for k in ("protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g"):
            add[k] = round(_num(raw.get(k), 0, 200) or 0, 1)
        opt["add"] = add
        opt["ingredient"] = _text(raw.get("ingredient"), 60) or label
    return opt


def clean_asks(raw: Any) -> list[dict]:
    """The model's ``asks``, checked: at most two questions, 2–4 answers
    each, short texts, bounded amounts, unique ids. Anything odd is
    dropped rather than shown."""
    out: list[dict] = []
    seen: set[str] = set()
    for i, a in enumerate(raw if isinstance(raw, list) else []):
        if len(out) >= MAX_ASKS or not isinstance(a, dict):
            continue
        question = _text(a.get("question"), QUESTION_MAX)
        aid = _clean_id(a.get("id"), f"q{i}")
        if not question or aid in seen:
            continue
        opts, ids = [], set()
        for j, o in enumerate((a.get("options") if isinstance(a.get("options"), list) else [])[:MAX_OPTIONS]):
            c = clean_option(o, j)
            if c and c["id"] not in ids:
                ids.add(c["id"])
                opts.append(c)
        if len(opts) < 2:
            continue
        seen.add(aid)
        out.append({"id": aid, "question": question, "options": opts})
    return out


def open_asks(analysis: dict) -> list[dict]:
    done = set((analysis or {}).get("asks_done") or [])
    return [a for a in (analysis or {}).get("asks") or [] if a.get("id") not in done]


def apply_option(analysis: dict, ask_id: str, option_id: str) -> dict | None:
    """A copy of ``analysis`` with one answer applied (an added ingredient,
    or the whole portion scaled), the question marked done. None when the
    question or answer is unknown or already answered."""
    ask = next((a for a in open_asks(analysis) if a.get("id") == ask_id), None)
    opt = next((o for o in (ask or {}).get("options") or [] if o.get("id") == option_id), None)
    if opt is None:
        return None
    out = json.loads(json.dumps(analysis))
    nut = dict(out.get("nutrition") or {})
    if opt.get("scale"):
        f = float(opt["scale"])
        for ing in out.get("ingredients") or []:
            if isinstance(ing, dict):
                for k in ("estimated_grams", "estimated_calories"):
                    if isinstance(ing.get(k), (int, float)):
                        ing[k] = round(ing[k] * f)
        for k in _NUTRIENTS:
            nut[k] = round(float(nut.get(k) or 0) * f, 1)
    elif opt.get("add"):
        add = opt["add"]
        ings = list(out.get("ingredients") or [])
        ings.append({"name": opt.get("ingredient") or opt["label"], "estimated_grams": add.get("grams") or 0,
                     "estimated_calories": add["calories"]})
        out["ingredients"] = ings
        for k in _NUTRIENTS:
            nut[k] = round(float(nut.get(k) or 0) + float(add.get(k) or 0), 1)
    out["nutrition"] = nut
    out["asks_done"] = list(out.get("asks_done") or []) + [ask_id]
    out.setdefault("asks_answers", {})[ask_id] = option_id
    return out


def asks_json(analysis: dict) -> list[dict]:
    """The open questions as the app gets them (no amounts)."""
    return [{"id": a["id"], "question": a["question"],
             "options": [{"id": o["id"], "label": o["label"]} for o in a["options"]]}
            for a in open_asks(analysis)]


# --------------------------------------------------------------- storage --

_COLS = ("id", "user_id", "status", "analysis", "raw", "note", "file_id", "meal_type", "source",
         "chat_id", "card_message_id", "tip_key", "late", "saved_meal_id", "created_at", "updated_at")


def _row(row) -> dict:
    d = dict(zip(_COLS, row))
    try:
        d["analysis"] = json.loads(d["analysis"] or "{}")
    except (TypeError, ValueError):
        d["analysis"] = {}
    return d


def create(conn, user_id: int, analysis: dict, raw: str, *, note: str = "", file_id: str = "",
           photo: bytes | None = None, meal_type: str | None = None, source: str = "chat",
           chat_id: int | None = None, tip_key: str | None = None, late: bool = False) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO meal_drafts (user_id, analysis, raw, note, file_id, photo, meal_type, source, "
            "chat_id, tip_key, late) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (user_id, json.dumps(analysis, ensure_ascii=False), raw, note[:500], file_id or None, photo,
             meal_type, source, chat_id, tip_key, bool(late)))
        draft_id = int(cur.fetchone()[0])
    from lib import quota_ledger
    quota_ledger.settle(conn, "success", commit=False)
    conn.commit()
    schedule_autosave(conn, user_id, draft_id)
    return draft_id


def get(conn, user_id: int, draft_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(_COLS)} FROM meal_drafts WHERE id = %s AND user_id = %s",
                    (draft_id, user_id))
        row = cur.fetchone()
    return _row(row) if row else None


def photo_of(conn, user_id: int, draft_id: int) -> bytes | None:
    with conn.cursor() as cur:
        cur.execute("SELECT photo FROM meal_drafts WHERE id = %s AND user_id = %s", (draft_id, user_id))
        row = cur.fetchone()
    return bytes(row[0]) if row and row[0] is not None else None


def open_drafts(conn, user_id: int, day_of: Any = None) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(_COLS)} FROM meal_drafts WHERE user_id = %s AND status = 'open' "
                    "ORDER BY id", (user_id,))
        rows = cur.fetchall() or []
    return [_row(r) for r in rows]


def newest_open(conn, user_id: int) -> dict | None:
    drafts = open_drafts(conn, user_id)
    return drafts[-1] if drafts else None


def by_card(conn, user_id: int, message_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(_COLS)} FROM meal_drafts WHERE user_id = %s AND card_message_id = %s "
                    "ORDER BY id DESC LIMIT 1", (user_id, message_id))
        row = cur.fetchone()
    return _row(row) if row else None


def set_card(conn, user_id: int, draft_id: int, message_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE meal_drafts SET card_message_id = %s WHERE id = %s AND user_id = %s",
                    (message_id, draft_id, user_id))
    conn.commit()


_ASK_KEYS = ("asks", "asks_done", "asks_answers")


def _plain(analysis: Any) -> dict:
    """An analysis without the draft's questions: what a correction stores."""
    if isinstance(analysis, str):
        try:
            analysis = json.loads(analysis)
        except ValueError:
            return {}
    return {k: v for k, v in (analysis or {}).items() if k not in _ASK_KEYS} if isinstance(analysis, dict) else {}


def edit_base(conn, user_id: int, draft_id: int) -> dict | None:
    """The draft before its hand edits since the last other change, or None."""
    with conn.cursor() as cur:
        cur.execute("SELECT edit_base FROM meal_drafts WHERE id = %s AND user_id = %s",
                    (draft_id, user_id))
        row = cur.fetchone()
    conn.commit()
    return _plain(row[0]) if row and row[0] else None


def _same_food(a: dict, b: dict) -> bool:
    """Equal for a correction: the same grams per ingredient and calories
    within rounding (an edit changed back)."""
    def grams(x):
        return [round(float(i.get("estimated_grams") or 0)) for i in x.get("ingredients") or []
                if isinstance(i, dict)]

    def kcal(x):
        return float((x.get("nutrition") or {}).get("calories") or 0)
    return grams(a) == grams(b) and abs(kcal(a) - kcal(b)) <= max(2.0, 0.01 * kcal(a))


def _record_edits(conn, user_id: int, base: Any, now: Any) -> bool:
    """One "manual" correction from ``base`` (the draft before the user's
    hand edits) to ``now``. Best-effort, as every correction."""
    if not base or _plain(base) == _plain(now) or _same_food(_plain(base), _plain(now)):
        return False
    try:
        from lib import personalization
        return bool(personalization.record_correction(conn, user_id, source="manual",
                                                      original=_plain(base), corrected=_plain(now)))
    except Exception as exc:
        from lib.log import warn
        warn("draft_correction_failed", error_type=type(exc).__name__, user_id=user_id)
        return False


def flush_edits(conn, user_id: int, draft_id: int) -> bool:
    """Record the hand edits made so far (the draft is about to change
    another way: a fix in words, another dish, an answer) and start over."""
    with conn.cursor() as cur:
        cur.execute("SELECT edit_base, analysis FROM meal_drafts WHERE id = %s AND user_id = %s "
                    "AND status = 'open' AND edit_base IS NOT NULL", (draft_id, user_id))
        row = cur.fetchone()
        if not row:
            return False
        cur.execute("UPDATE meal_drafts SET edit_base = NULL WHERE id = %s AND user_id = %s",
                    (draft_id, user_id))
    conn.commit()
    return _record_edits(conn, user_id, row[0], row[1])


def update(conn, user_id: int, draft_id: int, analysis: dict, raw: str | None = None,
           meal_type: str | None = None, edits: str = "flush") -> None:
    """A changed draft; its 10 minutes start again. ``edits``:
    "manual" — the user changed grams or nutrition by hand; the draft
    before the first such change is kept and becomes one correction on
    save. "keep" — the food did not change (only the meal type). "flush"
    — any other change: the hand edits so far are recorded first."""
    if edits == "flush":
        flush_edits(conn, user_id, draft_id)
    sets = ["analysis = %s", "updated_at = now()"]
    if edits == "manual":
        sets.append("edit_base = COALESCE(edit_base, analysis)")
    vals: list = [json.dumps(analysis, ensure_ascii=False)]
    if raw is not None:
        sets.append("raw = %s")
        vals.append(raw)
    if meal_type is not None:
        sets.append("meal_type = %s")
        vals.append(meal_type)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE meal_drafts SET {', '.join(sets)} WHERE id = %s AND user_id = %s "
                    "AND status = 'open'", [*vals, draft_id, user_id])
    conn.commit()
    schedule_autosave(conn, user_id, draft_id)


def discard(conn, user_id: int, draft_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM meal_drafts WHERE id = %s AND user_id = %s AND status = 'open'",
                    (draft_id, user_id))
        n = cur.rowcount or 0
    conn.commit()
    try:
        scheduler.cancel(conn, AUTOSAVE_KIND, user_id, dedupe_key=_job_key(draft_id))
    except Exception:
        conn.rollback()
    return n > 0


def _job_key(draft_id: int) -> str:
    return f"draft:{draft_id}"


def schedule_autosave(conn, user_id: int, draft_id: int) -> None:
    try:
        scheduler.schedule(conn, AUTOSAVE_KIND, user_id, timedelta(minutes=AUTOSAVE_MIN),
                           {"draft_id": draft_id}, dedupe_key=_job_key(draft_id),
                           expires_at=_now() + timedelta(days=KEEP_SAVED_DAYS))
    except Exception as exc:
        conn.rollback()
        from lib.log import error
        error("draft_autosave_schedule_failed", exc=exc, user_id=user_id)


# ------------------------------------------------------------------ save --

def meal_like(draft: dict, profile: dict | None) -> dict:
    """A draft in the shape of a ``meals`` row (cards, the app's JSON)."""
    from lib import diary
    a = draft.get("analysis") or {}
    nut = a.get("nutrition") or {}
    created = draft.get("created_at")
    when = created if isinstance(created, datetime) else diary.parse_iso(created) or _now()
    return {
        "id": int(draft["id"]), "user_id": draft["user_id"],
        "meal_type": draft.get("meal_type") or diary.meal_type_for_hour(diary.local_dt(profile, when).hour),
        "description": a.get("description") or a.get("dish_name") or "",
        "ingredients": a.get("ingredients") or [],
        "allergen_warnings": a.get("allergen_flags") or [], "crohn_warnings": a.get("crohn_flags") or [],
        **{k: nut.get(k) or 0 for k in _NUTRIENTS},
        "photo_file_id": draft.get("file_id") or "",
        "ai_raw_response": json.dumps(a, ensure_ascii=False),
        "is_favorite": 0, "date": diary.local_dt(profile, when).date().isoformat(),
        "created_at": when, "eaten_at": when, "card_message_id": draft.get("card_message_id"),
        "draft": True,
    }


def confirm(conn, user_id: int, draft_id: int, profile: dict | None = None) -> dict | None:
    """Save the draft into ``meals``. Returns ``{meal_id, meal_type, prev,
    draft, already}`` (``already``: it was saved before), or None when no
    such draft is left (discarded)."""
    from lib import diary
    from lib.database import get_profile
    from lib.handlers import diary as dh
    # Lock before reading the analysis. A concurrent save waits for the same
    # result, and a disconnect rolls back the meal and releases the open draft.
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_COLS)} FROM meal_drafts "
                        "WHERE id = %s AND user_id = %s FOR UPDATE", (draft_id, user_id))
            row = cur.fetchone()
        draft = _row(row) if row else None
        if not draft or draft["status"] != "open":
            conn.commit()
            if draft and draft["status"] == "saved":
                return {"meal_id": draft["saved_meal_id"], "draft": draft, "already": True,
                        "meal_type": draft.get("meal_type"), "prev": True}
            return None
        with conn.cursor() as cur:
            cur.execute("SELECT edit_base FROM meal_drafts WHERE id = %s", (draft_id,))
            edit_base = (cur.fetchone() or [None])[0]
        profile = profile or get_profile(conn, user_id) or {}
        analysis = dict(draft["analysis"] or {})
        for k in ("asks", "asks_done", "asks_answers"):
            analysis.pop(k, None)
        # What is logged, not the model's first answer: later edits start here.
        raw = json.dumps(analysis, ensure_ascii=False)
        created = (draft["created_at"] if isinstance(draft["created_at"], datetime)
                   else diary.parse_iso(draft["created_at"]) or _now())
        saved = dh.save_analysed(conn, user_id, profile, analysis, raw, note=draft.get("note") or "",
                                 file_id=draft.get("file_id") or "", meal_type=draft.get("meal_type"),
                                 draft_time=created)
        meal_id = int(saved["meal_id"])
        photo = photo_of(conn, user_id, draft_id)
        if photo:
            from lib import meal_photos
            meal_photos.save(conn, user_id, meal_id, photo, commit=False)
        with conn.cursor() as cur:
            cur.execute("UPDATE meal_drafts SET status = 'saved', saved_meal_id = %s, photo = NULL, "
                        "updated_at = now() WHERE id = %s AND user_id = %s", (meal_id, draft_id, user_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    # Hand edits of grams or nutrition: one correction, model's figures to
    # the saved ones. It already teaches the usual portion (strongly), so
    # the ordinary "eaten as is" learning is skipped for this meal.
    corrected = _record_edits(conn, user_id, edit_base, analysis)
    dh._after_save(conn, user_id, profile, analysis, day=diary.local_dt(profile, created).date().isoformat(),
                   learn=not corrected)
    try:
        scheduler.cancel(conn, AUTOSAVE_KIND, user_id, dedupe_key=_job_key(draft_id))
    except Exception:
        conn.rollback()
    draft["status"], draft["saved_meal_id"] = "saved", meal_id
    return {"meal_id": meal_id, "meal_type": saved["meal_type"], "prev": saved["prev"],
            "draft": draft, "already": False}


def due(conn, user_id: int | None = None) -> list[tuple[int, int]]:
    """(user_id, draft_id) of open drafts unchanged for 10 minutes."""
    sql = ("SELECT user_id, id FROM meal_drafts WHERE status = 'open' "
           f"AND updated_at < now() - INTERVAL '{AUTOSAVE_MIN} minutes'")
    params: tuple = ()
    if user_id is not None:
        sql += " AND user_id = %s"
        params = (user_id,)
    with conn.cursor() as cur:
        cur.execute(sql + " ORDER BY id LIMIT 500", params)
        return [(int(r[0]), int(r[1])) for r in cur.fetchall() or []]


def save_all_open(conn, user_id: int, *, only_due: bool = False) -> list[dict]:
    """Save the user's open drafts (all, or those past their 10 minutes)
    and refresh their chat cards. A new meal arriving calls this."""
    from lib.handlers import diary as dh
    ids = [d for _, d in due(conn, user_id)] if only_due else [d["id"] for d in open_drafts(conn, user_id)]
    done = []
    for draft_id in ids:
        try:
            res = confirm(conn, user_id, draft_id)
        except Exception as exc:
            from lib.log import error
            error("draft_autosave_failed", exc=exc, user_id=user_id)
            continue
        if res and not res["already"]:
            done.append(res)
            try:
                dh.after_draft_saved(conn, user_id, res, auto=True)
            except Exception as exc:
                conn.rollback()
                from lib.log import error
                error("draft_card_refresh_failed", exc=exc, user_id=user_id)
    return done


def save_due_everywhere(conn) -> int:
    """Every user's drafts past their 10 minutes (the hourly cron, before
    the evening summary counts the day). Also drops old saved rows."""
    users = sorted({u for u, _ in due(conn)})
    n = 0
    for uid in users:
        n += len(save_all_open(conn, uid, only_due=True))
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM meal_drafts WHERE status = 'saved' "
                        f"AND updated_at < now() - INTERVAL '{KEEP_SAVED_DAYS} days'")
        conn.commit()
    except Exception:
        conn.rollback()
    return n


@scheduler.handler(AUTOSAVE_KIND)
def _autosave_job(conn, job) -> None:
    draft_id = int((job.payload or {}).get("draft_id") or 0)
    if not job.user_id or not draft_id:
        return
    draft = get(conn, int(job.user_id), draft_id)
    if not draft or draft["status"] != "open":
        return
    updated = draft["updated_at"]
    if isinstance(updated, datetime) and _now() - updated < timedelta(minutes=AUTOSAVE_MIN) - timedelta(seconds=20):
        raise scheduler.Retry(timedelta(minutes=AUTOSAVE_MIN) - (_now() - updated), "draft changed")
    save_all_open(conn, int(job.user_id), only_due=True)
