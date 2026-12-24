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
SWAP_KCAL_MAX = 2500
SWAP_GRAMS_MAX = 1500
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


# Words about the open draft itself: "it's chicken, not turkey", "less
# bread", "I ate half". Without a draft these may describe a new meal, so
# they are read this way only while one is waiting for "Save".
_ABOUT_DRAFT_RE = re.compile(
    r"^\s*(?:(?:ні|нет|no)[\s,.!]+)?(?:"  # noqa: i18n
    r"(?:це|это|помилка|ошибка)\b"  # noqa: i18n
    r"|не\s+(?!їв|їла|їм|ел|хоч|буд|зна)\w"  # noqa: i18n
    r"|(?:менше|більше|меньше|больше)\b"  # noqa: i18n
    r"|(?:[\w'’ʼ-]+\s+){1,2}(?:менше|більше|меньше|больше)\s*[.!]?$"  # noqa: i18n
    r"|(?:я\s+)?(?:з['’ʼ]?ї(?:в|ла)\s+|съел[аи]?\s+)?(?:(?:тільки|лише|десь|только)\s+)?"  # noqa: i18n
    r"(?:половин|третин|чверть)\w*(?:\s+порці\w+|\s+порци\w+)?\s*[.!]?$"  # noqa: i18n
    r"|it['’]?s\b|it\s+is\b|wrong\b|not\s+\w|less\b|more\b"
    r"|(?:i\s+ate\s+)?(?:only\s+)?half(?:\s+of\s+it)?\s*[.!]?$"
    r")", re.IGNORECASE)
# One food and its weight: "buckwheat 200 g", "200 g of buckwheat".
_FOOD_GRAMS_RE = re.compile(
    r"^\s*(?:\d{1,4}\s*(?:г|гр|грам\w*|мл|g|gr|grams?|ml)\.?\s+(?:of\s+)?)?(?P<food>[^\W\d_][\w'’ʼ-]{2,}(?:\s+[^\W\d_][\w'’ʼ-]*)?)"  # noqa: i18n
    r"(?:\s+\d{1,4}\s*(?:г|гр|грам\w*|мл|g|gr|grams?|ml)\.?)?\s*$", re.IGNORECASE)  # noqa: i18n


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


def about_draft(text: str, draft: dict | None) -> bool:
    """The words correct ``draft`` (the open one) rather than name a new
    meal. Taken for a new meal, they would save the wrong draft unasked and
    log the food twice. A question is never a correction."""
    s = (text or "").strip()
    if not draft or not s or s.startswith("/") or len(s) > 200 or s.endswith("?"):
        return False
    if looks_like_addition(s) or _ABOUT_DRAFT_RE.search(s):
        return True
    m = _FOOD_GRAMS_RE.match(s) if re.search(r"\d", s) else None
    if not m:
        return False
    stem = m["food"].split()[0].lower()[:4]
    names = [str(i.get("name") or "") for i in (draft.get("analysis") or {}).get("ingredients") or []
             if isinstance(i, dict)]
    return any(w.lower().startswith(stem) for n in names for w in re.findall(r"[\w'’ʼ-]+", n))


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
    replaces = _text(raw.get("replaces"), 60)
    kcal = _num(raw.get("calories"), 0, SWAP_KCAL_MAX if replaces else ADD_KCAL_MAX)
    if kcal or (replaces and kcal is not None):
        grams = _num(raw.get("grams"), 0, SWAP_GRAMS_MAX if replaces else ADD_GRAMS_MAX) or 0
        amount = {"calories": round(kcal), "grams": round(grams)}
        for k in ("protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g"):
            amount[k] = round(_num(raw.get(k), 0, 500 if replaces else 200) or 0, 1)
        opt["swap" if replaces else "add"] = amount
        if replaces:
            opt["replaces"] = replaces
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


_LINK_RE = re.compile(r"\s(з|зі|із|с|со|в|у|на|без|with|in|on|without|and|і|и|та)\s", re.IGNORECASE)  # noqa: i18n


def _head(name: Any) -> list[str]:
    """The words that say what a food is: "coffee with milk" is coffee, not
    milk (the part before a linking word such as with / in)."""
    s = " " + str(name or "").lower() + " "
    s = _LINK_RE.split(s, maxsplit=1)[0]
    return re.findall(r"[^\W\d_]{3,}", s)


def _word_match(a: str, b: str) -> bool:
    n = max(3, min(5, min(len(a), len(b)) - 1))
    return a[:n] == b[:n]


def _alike(name: Any, other: Any) -> bool:
    return any(_word_match(a, b) for a in _head(name) for b in _head(other))


def _target(ings: list, ask: dict, opt: dict) -> int | None:
    """The listed ingredient an answer is about, or None.

    A "replaces" answer names it. An "add" answer is taken as a kind answer
    too (drafts made before "replaces" existed, or a model that still adds)
    when its food is already listed and either its grams are about the same
    or another answer of the question is about the same ingredient: "Which
    cheese? Cottage cheese 100 g" for "cheese 100 g" must not count two."""
    rows = [(i, g) for i, g in enumerate(ings) if isinstance(g, dict)]
    if opt.get("swap"):
        want = opt.get("replaces") or ""
        exact = [i for i, g in rows if str(g.get("name") or "").strip().lower() == want.lower()]
        if exact:
            return exact[0]
        near = [i for i, g in rows if _alike(g.get("name"), want) or _alike(g.get("name"), opt.get("ingredient"))]
        if near:
            return near[0]
        return rows[0][0] if len(rows) == 1 else None
    add = opt.get("add")
    if not add:
        return None
    for i, g in rows:
        if not _alike(g.get("name"), opt.get("ingredient") or opt.get("label")):
            continue
        og, ng = float(g.get("estimated_grams") or 0), float(add.get("grams") or 0)
        if og > 0 and ng > 0 and 0.6 <= ng / og <= 1.6:
            return i
        others = [o for o in ask.get("options") or [] if o is not opt and o.get("add")
                  and _alike(g.get("name"), o.get("ingredient") or o.get("label"))]
        if others:
            return i
    return None


def _portion_text(old: Any, grams: float) -> str:
    """"~350 g" for the new total, in the unit the old text used."""
    m = re.search(r"\b(г|гр|g|ml|мл)\b", str(old or ""), re.IGNORECASE)  # noqa: i18n
    unit = m.group(1) if m else "g"
    return f"~{round(grams)} {unit}"


def _sync(out: dict, composition_changed: bool) -> None:
    """Fields that follow the ingredients: the portion line, and the
    per-100 g figures of the dish once its make-up changed."""
    grams = sum(float(g.get("estimated_grams") or 0) for g in out.get("ingredients") or [] if isinstance(g, dict))
    if grams > 0:
        out["estimated_portion"] = _portion_text(out.get("estimated_portion"), grams)
    if composition_changed:
        out.pop("dish100", None)
    dish = out.get("_dish")
    if isinstance(dish, dict) and grams > 0:
        if composition_changed:
            out.pop("_dish", None)
        else:
            dish["grams"] = round(grams)


def apply_option(analysis: dict, ask_id: str, option_id: str) -> dict | None:
    """A copy of ``analysis`` with one answer applied (an added ingredient,
    another kind of a listed ingredient, or the whole portion scaled), the
    question marked done. None when the question or answer is unknown or
    already answered."""
    ask = next((a for a in open_asks(analysis) if a.get("id") == ask_id), None)
    opt = next((o for o in (ask or {}).get("options") or [] if o.get("id") == option_id), None)
    if opt is None:
        return None
    out = json.loads(json.dumps(analysis))
    nut = dict(out.get("nutrition") or {})
    ings = [g for g in out.get("ingredients") or []]
    target = _target(ings, ask, opt)
    changed = None
    # Answers do not depend on their order: an amount answered after a
    # portion scale is scaled too, the same as one answered before it.
    asks_scale = float(out.get("asks_scale") or 1)
    if opt.get("scale"):
        f = float(opt["scale"])
        for ing in ings:
            if isinstance(ing, dict):
                for k in ("estimated_grams", "estimated_calories"):
                    if isinstance(ing.get(k), (int, float)):
                        ing[k] = round(ing[k] * f)
                if isinstance(ing.get("added"), dict):
                    ing["added"] = {k: round(float(v or 0) * f, 1) for k, v in ing["added"].items()}
        for k in _NUTRIENTS:
            nut[k] = round(float(nut.get(k) or 0) * f, 1)
        out["asks_scale"] = round(asks_scale * f, 4)
        changed = False
    elif target is not None:
        old = ings[target]
        # The new kind keeps the amount the row has now (typed by hand or
        # scaled by a portion answer): its figures are per the answer's grams.
        given = opt.get("swap") or opt["add"]
        og, ag = float(old.get("estimated_grams") or 0), float(given.get("grams") or 0)
        f = og / ag if og > 0 and ag > 0 else asks_scale
        new = {k: (v * f if isinstance(v, (int, float)) else v) for k, v in given.items()}
        listed = sum(float(g.get("estimated_calories") or 0) for g in ings if isinstance(g, dict))
        share = float(old.get("estimated_calories") or 0) / listed if listed > 0 else (1.0 if len(ings) == 1 else 0.0)
        share = min(max(share, 0.0), 1.0)
        # The replaced food leaves with its own macros, not with a share of everybody's.
        from lib import ingredient_macros
        own = ingredient_macros.split(out)
        for k in _NUTRIENTS:
            had = float(nut.get(k) or 0)
            left = had - own[target][k] if own and k in own[target] else had * (1 - share)
            nut[k] = round(max(0.0, left) + float(new.get(k) or 0), 1)
        name = opt.get("ingredient") or opt["label"]
        ings[target] = {"name": name, "estimated_grams": round(new.get("grams") or old.get("estimated_grams") or 0),
                        "estimated_calories": round(new["calories"])}
        if len(ings) == 1:
            title = name[:1].upper() + name[1:]
            out["dish_name"] = title
            out["description"] = title
        changed = True
    elif opt.get("add"):
        add = {k: float(v or 0) * asks_scale for k, v in opt["add"].items()}
        # "added": what this row put on top, so a picked alternative keeps it.
        ings.append({"name": opt.get("ingredient") or opt["label"], "estimated_grams": round(add.get("grams") or 0),
                     "estimated_calories": round(add["calories"]),
                     "added": {k: round(add.get(k) or 0, 1) for k in _NUTRIENTS}})
        for k in _NUTRIENTS:
            nut[k] = round(float(nut.get(k) or 0) + float(add.get(k) or 0), 1)
        changed = True
    out["ingredients"] = ings
    out["nutrition"] = nut
    if changed is not None:
        _sync(out, composition_changed=changed)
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
           meal_type: str | None = None, edits: str = "flush", since: Any = None) -> bool:
    """A changed draft; its 10 minutes start again. ``edits``:
    "manual" — the user changed grams or nutrition by hand; the draft
    before the first such change is kept and becomes one correction on
    save. "keep" — the food did not change (only the meal type). "flush"
    — any other change: the hand edits so far are recorded first.

    ``since``: the ``updated_at`` the change was made from; when the draft
    changed after it (another answer, a fix in words) nothing is written.
    False when nothing was written: changed meanwhile, saved or gone."""
    if since is not None:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM meal_drafts WHERE id = %s AND user_id = %s AND status = 'open' "
                        "AND updated_at = %s", (draft_id, user_id, since))
            fresh = cur.fetchone() is not None
        conn.commit()
        if not fresh:
            return False
    if edits == "flush" and flush_edits(conn, user_id, draft_id):
        analysis = {**analysis, "_learned": True}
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
    where = " AND updated_at = %s" if since is not None else ""
    with conn.cursor() as cur:
        cur.execute(f"UPDATE meal_drafts SET {', '.join(sets)} WHERE id = %s AND user_id = %s "
                    f"AND status = 'open'{where}", [*vals, draft_id, user_id] + ([since] if since is not None else []))
        written = (cur.rowcount or 0) > 0
    conn.commit()
    if written:
        schedule_autosave(conn, user_id, draft_id)
    return written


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
    # A fix in words, a picked alternative or flushed hand edits were
    # learned when they happened ("_learned"): not a second time here.
    corrected = _record_edits(conn, user_id, edit_base, analysis)
    dh._after_save(conn, user_id, profile, analysis, day=diary.local_dt(profile, created).date().isoformat(),
                   learn=not (corrected or (analysis or {}).get("_learned")))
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
