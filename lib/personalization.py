"""Photo-correction learning loop (F-7).

Two surfaces:

1. ``record_correction()`` — audit trail. Called when the user manually
   corrects an analysis (typed text override), recalculates, or picks an
   alternate that wasn't the model's top guess.

2. ``upsert_alias_from_meal()`` + ``aliases_prompt_block()`` — derived
   personalization. After each accepted meal we EWMA-update the user's
   "usual" portion + macros for that dish name. On every subsequent
   vision/text call we prepend the top-N aliases as a few-shot block so
   the model anchors its estimate to the user's actual habits.

Both are best-effort and wrapped at call sites — failures here NEVER
break meal-save UX.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional


# EWMA weight given to the new sample. Lower α = more stable defaults
# but slower to track real change. 0.3 is a reasonable midpoint.
_EWMA_ALPHA = 0.3

# Below this sample count we don't include the alias in the few-shot
# block — one observation isn't enough to generalize.
_MIN_SAMPLES_FOR_PROMPT = 2

# Max aliases prepended to any single analysis prompt. Caps token cost.
_PROMPT_MAX_ALIASES = 8

# What the user said is the value, not evidence to blend: with 0.8 a guess of
# 120 g corrected to 50 g was remembered as 64 g and offered the next time.
_CORRECTION_ALPHA = 1.0
# An ingredient changed by less than this share is not a correction.
_INGREDIENT_CHANGE_MIN = 0.15
# Ingredients in the prompt: seen this often, or corrected at least once.
_MIN_INGREDIENT_SAMPLES = 3
_PROMPT_MAX_INGREDIENTS = 12
_PROMPT_MAX_HABITS = 8

# Minimum chars / max chars for the alias key after normalization.
_MIN_ALIAS_LEN = 3
_MAX_ALIAS_LEN = 60


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_alias(dish_name: str) -> str:
    """Lowercase + strip + length-clamp. Returns "" if unusable."""
    if not dish_name:
        return ""
    s = dish_name.strip().lower()
    # Collapse internal whitespace.
    s = " ".join(s.split())
    if len(s) < _MIN_ALIAS_LEN:
        return ""
    return s[:_MAX_ALIAS_LEN]


# ---------- Corrections audit trail ----------

def record_correction(
    conn,
    user_id: int,
    source: str,
    original: dict,
    corrected: dict,
) -> bool:
    """Persist a correction event; True when it was written.

    ``source`` is one of: "manual" (user typed an override after a photo),
    "recalc" (user requested a recalculation that yielded different macros),
    or "pick_alt" (F-6 user picked a non-top top_guesses candidate).
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO corrections
                   (user_id, source, original_json, corrected_json, created_at)
                   VALUES (%s, %s, %s, %s, %s)""",
                (
                    user_id,
                    source[:32],
                    json.dumps(original or {}, ensure_ascii=False),
                    json.dumps(corrected or {}, ensure_ascii=False),
                    _now_iso(),
                ),
            )
        conn.commit()
        written = True
    except Exception as exc:
        _failed(conn, "correction_write_failed", exc, user_id)
        written = False
    # 2026-12-19 (owner): the corrections used to be written and never read,
    # so the "usual portion" kept the model's first, wrong guess. Learn now.
    learn_from_correction(conn, user_id, original, corrected)
    return written


def recent_corrections(conn, user_id: int, limit: int = 20) -> list[dict]:
    """Latest ``limit`` correction rows for ``user_id``, newest first."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, source, original_json, corrected_json, created_at
               FROM corrections
               WHERE user_id = %s
               ORDER BY created_at DESC
               LIMIT %s""",
            (user_id, int(limit)),
        )
        rows = cur.fetchall()
    out: list[dict] = []
    for r in rows:
        try:
            orig = json.loads(r[2] or "{}")
        except (TypeError, ValueError):
            orig = {}
        try:
            corr = json.loads(r[3] or "{}")
        except (TypeError, ValueError):
            corr = {}
        out.append({
            "id": r[0],
            "source": r[1],
            "original": orig,
            "corrected": corr,
            "created_at": r[4],
        })
    return out


# ---------- Aliases (EWMA-tracked usual portions) ----------

def _portion_grams_from_analysis(analysis: dict) -> Optional[float]:
    """Best-effort gram extraction from an analysis dict.

    Prefers the sum of ``ingredients[].estimated_grams``; falls back to a
    cheap regex over ``estimated_portion`` if the ingredient list is empty.
    Returns None when nothing usable is present.
    """
    ings = analysis.get("ingredients") or []
    if isinstance(ings, list) and ings:
        total = 0.0
        any_gram = False
        for ing in ings:
            if not isinstance(ing, dict):
                continue
            try:
                g = float(ing.get("estimated_grams") or 0)
            except (TypeError, ValueError):
                continue
            if g > 0:
                total += g
                any_gram = True
        if any_gram:
            return total

    portion = analysis.get("estimated_portion") or ""
    # Match the first integer (with optional space) before "г" / "g" / "грам".  # noqa: i18n
    import re
    m = re.search(r"(\d{2,4})\s*(?:г|g|грам)", str(portion).lower())  # noqa: i18n
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def upsert_alias_from_meal(
    conn,
    user_id: int,
    analysis: dict,
) -> None:
    """EWMA-update the user's alias for the dish in ``analysis`` and the
    usual amount of each of its ingredients.

    Called when a meal is accepted. Skips silently when the dish name or
    portion can't be extracted. Failures are swallowed — never break meal save.
    """
    _upsert_alias(conn, user_id, analysis, _EWMA_ALPHA, corrected=False)
    _learn_ingredients(conn, user_id, _ingredient_grams(analysis), _EWMA_ALPHA, corrected=False)


def _upsert_alias(conn, user_id: int, analysis: dict, alpha: float, corrected: bool) -> None:
    try:
        dish = (analysis.get("dish_name") or analysis.get("description") or "").strip()
        alias = _normalize_alias(dish)
        if not alias:
            return

        nutrition = analysis.get("nutrition") or {}
        try:
            kcal = float(nutrition.get("calories") or 0)
        except (TypeError, ValueError):
            kcal = 0.0
        if kcal <= 0:
            return

        try:
            protein_g = float(nutrition.get("protein_g") or 0)
            carbs_g   = float(nutrition.get("carbs_g")   or 0)
            fat_g     = float(nutrition.get("fat_g")     or 0)
        except (TypeError, ValueError):
            protein_g = carbs_g = fat_g = 0.0

        grams = _portion_grams_from_analysis(analysis) or 0.0

        a = alpha
        # The CASE expressions handle the "first sample" path: when the row
        # is fresh, default_* columns are zero/null — we replace rather than blend.
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO user_food_aliases
                       (user_id, alias, normalized_name,
                        default_grams, default_kcal,
                        default_protein_g, default_fat_g, default_carbs_g,
                        sample_count, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1, %s)
                   ON CONFLICT (user_id, alias) DO UPDATE SET
                       normalized_name   = EXCLUDED.normalized_name,
                       default_grams     = COALESCE(user_food_aliases.default_grams, 0) * (1 - %s) + EXCLUDED.default_grams * %s,
                       default_kcal      = COALESCE(user_food_aliases.default_kcal,  0) * (1 - %s) + EXCLUDED.default_kcal  * %s,
                       default_protein_g = COALESCE(user_food_aliases.default_protein_g, 0) * (1 - %s) + EXCLUDED.default_protein_g * %s,
                       default_fat_g     = COALESCE(user_food_aliases.default_fat_g,     0) * (1 - %s) + EXCLUDED.default_fat_g     * %s,
                       default_carbs_g   = COALESCE(user_food_aliases.default_carbs_g,   0) * (1 - %s) + EXCLUDED.default_carbs_g   * %s,
                       sample_count = user_food_aliases.sample_count + 1,
                       updated_at = EXCLUDED.updated_at""",
                (
                    user_id, alias, dish[:80],
                    grams, kcal, protein_g, fat_g, carbs_g,
                    _now_iso(),
                    a, a,  a, a,  a, a,  a, a,  a, a,
                ),
            )
            if corrected:
                cur.execute(
                    "UPDATE user_food_aliases SET corrections = corrections + 1 "
                    "WHERE user_id = %s AND alias = %s",
                    (user_id, alias),
                )
        conn.commit()
    except Exception as exc:
        _failed(conn, "alias_write_failed", exc, user_id)


# ---------- Ingredients (usual amount per ingredient) ----------

def _ingredient_grams(analysis: dict | None) -> dict[str, tuple[str, float]]:
    """``{normalized name: (name as written, grams)}`` of an analysis;
    repeated names are summed."""
    out: dict[str, tuple[str, float]] = {}
    for ing in (analysis or {}).get("ingredients") or []:
        if not isinstance(ing, dict):
            continue
        label = " ".join(str(ing.get("name") or "").split())[:_MAX_ALIAS_LEN]
        key = _normalize_alias(label)
        try:
            grams = float(ing.get("estimated_grams") or ing.get("grams") or 0)
        except (TypeError, ValueError):
            continue
        if not key or not 0 < grams <= 3000:
            continue
        prev = out.get(key)
        out[key] = (label, grams + (prev[1] if prev else 0.0))
    return out


def _learn_ingredients(conn, user_id: int, items: dict[str, tuple[str, float]],
                       alpha: float, corrected: bool) -> None:
    if not items:
        return
    try:
        with conn.cursor() as cur:
            for key, (label, grams) in items.items():
                cur.execute(
                    """INSERT INTO user_ingredient_portions
                           (user_id, name, label, grams, samples, corrections, updated_at)
                       VALUES (%s, %s, %s, %s, 1, %s, now())
                       ON CONFLICT (user_id, name) DO UPDATE SET
                           label = EXCLUDED.label,
                           grams = user_ingredient_portions.grams * (1 - %s) + EXCLUDED.grams * %s,
                           samples = user_ingredient_portions.samples + 1,
                           corrections = user_ingredient_portions.corrections + EXCLUDED.corrections,
                           updated_at = now()""",
                    (user_id, key, label, round(grams, 1), 1 if corrected else 0, alpha, alpha),
                )
        conn.commit()
    except Exception as exc:
        _failed(conn, "ingredient_write_failed", exc, user_id)


def learn_from_correction(conn, user_id: int, original: dict | None, corrected: dict | None) -> None:
    """The user fixed the bot's estimate: move the dish's usual portion and
    every ingredient they changed (by at least 15 %, or added) to exactly
    what they said. Best-effort, never raises."""
    try:
        if not isinstance(corrected, dict) or not corrected.get("nutrition"):
            return
        _upsert_alias(conn, user_id, corrected, _CORRECTION_ALPHA, corrected=True)
        before = _ingredient_grams(original if isinstance(original, dict) else {})
        changed = {}
        for key, (label, grams) in _ingredient_grams(corrected).items():
            old = before.get(key)
            if old is None or abs(grams - old[1]) / max(old[1], 1.0) >= _INGREDIENT_CHANGE_MIN:
                changed[key] = (label, grams)
        _learn_ingredients(conn, user_id, changed, _CORRECTION_ALPHA, corrected=True)
    except Exception as exc:
        _failed(conn, "correction_learn_failed", exc, user_id)


def usual_ingredients(conn, user_id: int, limit: int = _PROMPT_MAX_INGREDIENTS) -> list[dict]:
    """Ingredients this user eats often (or corrected), corrected first."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT name, label, grams, samples, corrections
               FROM user_ingredient_portions
               WHERE user_id = %s AND (samples >= %s OR corrections > 0)
                 AND updated_at > now() - interval '180 days'
               ORDER BY corrections DESC, samples DESC, updated_at DESC
               LIMIT %s""",
            (user_id, _MIN_INGREDIENT_SAMPLES, int(limit)),
        )
        rows = cur.fetchall() or []
    return [{"name": r[0], "label": r[1], "grams": float(r[2] or 0), "samples": int(r[3] or 0),
             "corrections": int(r[4] or 0)} for r in rows]


def forget_ingredient(conn, user_id: int, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_ingredient_portions WHERE user_id = %s AND name = %s",
                    (user_id, name))
        n = cur.rowcount or 0
    conn.commit()
    return n > 0


def frequent_aliases(conn, user_id: int, limit: int = _PROMPT_MAX_ALIASES) -> list[dict]:
    """Dishes for the prompt: corrected ones first, then the most eaten."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT normalized_name, default_grams, default_kcal, sample_count, corrections
               FROM user_food_aliases
               WHERE user_id = %s AND (sample_count >= %s OR corrections > 0) AND default_kcal > 0
               ORDER BY corrections DESC, sample_count DESC, updated_at DESC NULLS LAST
               LIMIT %s""",
            (user_id, _MIN_SAMPLES_FOR_PROMPT, int(limit)),
        )
        rows = cur.fetchall() or []
    return [{"normalized_name": r[0], "default_grams": float(r[1] or 0), "default_kcal": float(r[2] or 0),
             "sample_count": int(r[3] or 0), "corrections": int(r[4] or 0)} for r in rows]


def usual_portions(conn, user_id: int, names: list[str]) -> dict[str, int]:
    """dish name (as given) -> learned usual grams, for the dishes we have
    seen at least twice or the user corrected. Others are left out."""
    wanted = {n: _normalize_alias(n) for n in names}
    aliases = sorted({a for a in wanted.values() if a})
    if not aliases:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """SELECT alias, default_grams FROM user_food_aliases
               WHERE user_id = %s AND alias = ANY(%s) AND default_grams > 0
                 AND (sample_count >= %s OR corrections > 0)""",
            (user_id, aliases, _MIN_SAMPLES_FOR_PROMPT),
        )
        grams = {r[0]: int(round(float(r[1]))) for r in cur.fetchall() or []}
    return {n: grams[a] for n, a in wanted.items() if a in grams}


def recent_aliases(conn, user_id: int, limit: int = _PROMPT_MAX_ALIASES) -> list[dict]:
    """Top-N most-recently-touched aliases for the user."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT alias, normalized_name,
                      default_grams, default_kcal,
                      default_protein_g, default_fat_g, default_carbs_g,
                      sample_count, updated_at
               FROM user_food_aliases
               WHERE user_id = %s
               ORDER BY updated_at DESC NULLS LAST
               LIMIT %s""",
            (user_id, int(limit)),
        )
        rows = cur.fetchall()
    return [{
        "alias":             r[0],
        "normalized_name":   r[1],
        "default_grams":     float(r[2] or 0),
        "default_kcal":      float(r[3] or 0),
        "default_protein_g": float(r[4] or 0),
        "default_fat_g":     float(r[5] or 0),
        "default_carbs_g":   float(r[6] or 0),
        "sample_count":      int(r[7] or 0),
        "updated_at":        r[8],
    } for r in rows]


def delete_alias(conn, user_id: int, alias: str) -> bool:
    """User-initiated alias deletion (used by /aliases del flow). Returns True if a row was deleted."""
    norm = _normalize_alias(alias)
    if not norm:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM user_food_aliases WHERE user_id = %s AND alias = %s",
            (user_id, norm),
        )
        n = cur.rowcount or 0
    conn.commit()
    return n > 0


# ---------- Prompt assembly ----------

def aliases_prompt_block(
    conn,
    user_id: int,
    limit: int = _PROMPT_MAX_ALIASES,
) -> str:
    """Build a few-shot block to prepend to vision/text analysis prompts:
    the user's usual dishes, usual ingredient amounts (corrected ones first)
    and the habit notes of the nightly digest (lib/habits.py).

    Returns "" when there is nothing usable. Caller should append to the
    system prompt only when this returns non-empty.
    """
    body: list[str] = []
    try:
        dishes = frequent_aliases(conn, user_id, limit=limit)
    except Exception:
        _rollback(conn)
        dishes = []
    for r in dishes:
        grams, kcal = r["default_grams"], r["default_kcal"]
        portion_txt = f"~{int(round(grams))}g, " if grams > 0 else ""
        fixed = f" (corrected by the user {r['corrections']}x)" if r["corrections"] else ""
        body.append(f'- dish "{r["normalized_name"]}" usually {portion_txt}{int(round(kcal))} kcal{fixed}')
    try:
        ingredients = usual_ingredients(conn, user_id)
    except Exception:
        _rollback(conn)
        ingredients = []
    for r in ingredients:
        fixed = f" (corrected by the user {r['corrections']}x)" if r["corrections"] else ""
        body.append(f'- ingredient "{r["label"]}" usually ~{int(round(r["grams"]))}g{fixed}')
    try:
        habits = habit_notes(conn, user_id)
    except Exception:
        _rollback(conn)
        habits = []
    for text in habits:
        body.append(f"- habit: {text}")
    if not body:
        return ""
    header = (
        "USER PERSONALIZATION (what this user really eats: usual dishes and "
        "amounts learned from their diary and from their own corrections):"
    )
    footer = (
        "If the photo / description matches one of these dishes or "
        "ingredients and the amount is not clearly visible or stated, anchor "
        "your estimate on the user's usual amount. Items the user corrected are "
        "strong evidence: use exactly that amount unless the photo clearly shows otherwise. "
        "An amount the user states for this meal always wins. Use a fresh "
        "estimate when the appearance clearly differs."
    )
    # Stream C (FIX_PLAN 2.18): dish names were learned from earlier model /
    # user text and go into the SYSTEM prompt — tag them as data.
    from lib.security import untrusted_block
    return "\n".join([header, untrusted_block("\n".join(body), "user_dishes", max_chars=4000), footer])


def habit_notes(conn, user_id: int, limit: int = _PROMPT_MAX_HABITS) -> list[str]:
    """The nightly digest's notes (``user_memory_facts`` kind ``habit``)."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT text FROM user_memory_facts
               WHERE user_id = %s AND kind = 'habit' AND status = 'confirmed'
               ORDER BY id ASC LIMIT %s""",
            (user_id, int(limit)),
        )
        rows = cur.fetchall() or []
    return [str(r[0]) for r in rows if r and r[0]]


def _failed(conn, event: str, exc: Exception, user_id: int) -> None:
    """A write that must not break the caller failed: roll back and log the
    kind of error only (no dish names or numbers: they are the user's)."""
    _rollback(conn)
    try:
        from lib.log import warn
        warn(event, error_type=type(exc).__name__, user_id=user_id)
    except Exception:
        pass


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass
