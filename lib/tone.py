"""Assistant tone (N4) and the "no numbers" mode (N25), stream F.

Four choices, stored per user in ``wellbeing_prefs.tone`` (migration 220):

``soft``        "gentle friend" — the default;
``neutral``     "just the facts";
``direct``      "strict coach" — only by the user's own choice,
                and never under 18 or with BMI < 18.5 (RELEASE_2_0_PLAN.md
                §7: eating-disorder protection). If age or weight later make
                it unsafe, it silently falls back to ``soft``;
``no_numbers``  N25: soft voice, and calories / weight are hidden in the
                meal card and the summary (:func:`hide_numbers`).

Rules that hold in every tone (§7): no shaming, no diagnoses; the words
"relapse", "forbidden", "bad food" are never used (checked by a test over
``lib/i18n/*/wellbeing_f.json``).

For other streams
-----------------
* **E (meal card, summary owner I):** ``hide_numbers(profile)`` → True means
  drop the kcal / macro lines. Pass ``conn`` when you have one; otherwise a
  cached lookup (60 s) opens its own connection.
* **E (onboarding, profile):** ``prompt(profile, origin="onb")`` returns
  ``(text, reply_markup)`` for "How should I talk to you?". Taps (``tone:``) are
  handled by ``lib/handlers/wellbeing.py``; with origin ``onb`` it then
  calls ``lib.handlers.onboarding.after_tone_chosen(conn, chat_id, user_id,
  profile)`` if E defines it, so onboarding can continue.
* **H (N6 "may I have cake?"):** ``treat_question(profile, text)`` returns
  the direct-tone line "sure you want the cake?" — only with tone ``direct`` and
  only if the user set a weight goal themselves; otherwise None.
* ``phrase(key, profile)`` picks ``<key>.soft|neutral|direct``.
"""
from __future__ import annotations

import re
import time
from typing import Any

from lib import i18n as i18n_mod

PREFIX = "tone:"

SOFT = "soft"
NEUTRAL = "neutral"
DIRECT = "direct"
NO_NUMBERS = "no_numbers"
TONES: tuple[str, ...] = (SOFT, NEUTRAL, DIRECT, NO_NUMBERS)
DEFAULT_TONE = SOFT

# Short codes for callback_data (``tone:s:<code>:<origin>``).
CODES: dict[str, str] = {"s": SOFT, "n": NEUTRAL, "d": DIRECT, "x": NO_NUMBERS}
CODE_OF: dict[str, str] = {v: k for k, v in CODES.items()}
ORIGINS: dict[str, str] = {"p": "profile", "o": "onb", "w": "wellbeing"}
ORIGIN_CODE: dict[str, str] = {v: k for k, v in ORIGINS.items()}

MIN_AGE_DIRECT = 18
MIN_BMI_DIRECT = 18.5

_CACHE_TTL_S = 60.0
_cache: dict[int, tuple[str | None, float]] = {}


# ---------- storage ----------

def _open_conn():
    from lib.database import get_conn
    return get_conn()


def stored_tone(conn, user_id: int) -> str | None:
    """The tone the user picked, or None (never picked)."""
    with conn.cursor() as cur:
        cur.execute("SELECT tone FROM wellbeing_prefs WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    value = row[0] if row else None
    return value if value in TONES else None


def _cached_tone(user_id: int, conn=None) -> str | None:
    hit = _cache.get(user_id)
    if hit and time.monotonic() - hit[1] < _CACHE_TTL_S:
        return hit[0]
    own = conn is None
    try:
        if own:
            conn = _open_conn()
        value = stored_tone(conn, user_id)
    except Exception as exc:  # tone must never break a card or a summary
        _log("tone_lookup_failed", exc)
        try:
            if conn is not None and not own:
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
    _cache[user_id] = (value, time.monotonic())
    return value


def set_tone(conn, user_id: int, tone: str) -> None:
    if tone not in TONES:
        raise ValueError(f"unknown tone {tone!r}")
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO wellbeing_prefs (user_id, tone, updated_at)
               VALUES (%s, %s, NOW())
               ON CONFLICT (user_id) DO UPDATE SET tone = EXCLUDED.tone,
                                                   updated_at = NOW()""",
            (user_id, tone),
        )
    conn.commit()
    _cache[user_id] = (tone, time.monotonic())


def attach(conn, profile: dict | None) -> dict | None:
    """Put ``profile["tone"]`` (stored choice or None) into the dict, so
    later calls with this profile need no lookup."""
    if isinstance(profile, dict) and profile.get("user_id") and "tone" not in profile:
        try:
            profile["tone"] = stored_tone(conn, int(profile["user_id"]))
        except Exception as exc:
            _log("tone_attach_failed", exc)
            try:
                conn.rollback()
            except Exception:
                pass
            profile["tone"] = None
    return profile


def _reset_cache_for_tests() -> None:
    _cache.clear()


# ---------- rules ----------

def bmi(profile: dict | None) -> float | None:
    p = profile or {}
    try:
        w = float(p.get("weight_kg") or 0)
        h = float(p.get("height_cm") or 0)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return w / ((h / 100.0) ** 2)


def direct_allowed(profile: dict | None) -> bool:
    """§7: the strict tone needs a known age of 18+ and BMI not under 18.5.
    Unknown age counts as not allowed (safer)."""
    p = profile or {}
    try:
        age = int(p.get("age") or 0)
    except (TypeError, ValueError):
        age = 0
    if age < MIN_AGE_DIRECT:
        return False
    b = bmi(p)
    return not (b is not None and b < MIN_BMI_DIRECT)


def direct_offerable(profile: dict | None) -> bool:
    """Whether to show the direct tone as a choice. The basic onboarding no
    longer asks age or height (2026-12-17), so an unknown age does not hide
    the button: picking it asks the missing answers first
    (``lib/handlers/training.py``) and only then applies ``direct_allowed``.
    A known age under 18 or a known low BMI still hides it."""
    p = profile or {}
    try:
        age = int(p.get("age") or 0)
    except (TypeError, ValueError):
        age = 0
    if age and age < MIN_AGE_DIRECT:
        return False
    b = bmi(p)
    return not (b is not None and b < MIN_BMI_DIRECT)


def allowed_tones(profile: dict | None) -> tuple[str, ...]:
    return tuple(t for t in TONES if t != DIRECT or direct_offerable(profile))


def get_tone(profile: dict | None, conn=None) -> str:
    """Effective tone: the stored choice (``profile["tone"]`` if present,
    else looked up), ``soft`` by default, ``direct`` downgraded to ``soft``
    when it is not allowed for this profile."""
    p = profile or {}
    if "tone" in p:
        tone = p.get("tone")
    elif p.get("user_id"):
        tone = _cached_tone(int(p["user_id"]), conn)
    else:
        tone = None
    if tone not in TONES:
        tone = DEFAULT_TONE
    if tone == DIRECT and not direct_allowed(p):
        tone = SOFT
    return tone


def voice(profile: dict | None, conn=None) -> str:
    """``soft`` / ``neutral`` / ``direct`` — how texts are phrased.
    ``no_numbers`` speaks softly."""
    tone = get_tone(profile, conn)
    return SOFT if tone == NO_NUMBERS else tone


def hide_numbers(profile: dict | None, conn=None) -> bool:
    """N25: True = do not show calories, macros or weight to this user (meal
    card, evening summary). Called by the owners of those texts."""
    return get_tone(profile, conn) == NO_NUMBERS


def has_weight_goal(profile: dict | None) -> bool:
    """The user set a weight-loss goal themselves: ``goal == "lose"`` or a
    target weight below the current one."""
    p = profile or {}
    if (p.get("goal") or "") == "lose":
        return True
    try:
        target = float(p.get("target_weight_kg") or 0)
        weight = float(p.get("weight_kg") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < target < weight


def _lexicon_rx(name: str) -> re.Pattern:
    from lib.wellbeing import lexicon_regex
    return lexicon_regex(name)


def is_treat(text: str | None) -> bool:
    return bool(text) and bool(_lexicon_rx("treats").search(text.lower()))


def mentions_guilt(text: str | None) -> bool:
    """Words of guilt / punishment about food (§7): soften, offer N25."""
    return bool(text) and bool(_lexicon_rx("guilt").search(text.lower()))


def treat_question(profile: dict | None, text: str | None, conn=None) -> str | None:
    """'Sure you want the cake?' — only with tone ``direct`` (picked by the user,
    allowed by §7) and only when the user set a weight goal themselves."""
    if not is_treat(text) or not has_weight_goal(profile):
        return None
    if get_tone(profile, conn) != DIRECT:
        return None
    return i18n_mod.t("tone.treat_question", locale=i18n_mod.locale_of(profile))


# One or two English lines for the assistant's system prompt (stream H,
# /ask). Section 7 holds in every tone, so it is restated for direct.
_PROMPT_BLOCKS: dict[str, str] = {
    SOFT: ("Tone: gentle, warm friend. Encourage, never pressure; no judgement "
           "about food."),
    NEUTRAL: "Tone: neutral and factual. Short, plain answers without emotional "
             "language or judgement.",
    DIRECT: ("Tone: direct coach, chosen by the user. Be frank and brief and "
             "remind them of their own goal, but never shame, never call food "
             "bad or forbidden."),
    NO_NUMBERS: ("Tone: gentle. 'No numbers' mode: do not mention calories, "
                 "macros, grams or body weight; talk about foods, variety, "
                 "plants and how the user feels."),
}


def prompt_block(conn, user_id: int, profile: dict | None) -> str | None:
    """Tone instructions for an LLM system prompt (stream H's /ask).
    None when the feature is off for the user (the assistant keeps its own
    soft default)."""
    from lib import flags
    if not user_id or not flags.is_enabled("wellbeing", user_id):
        return None
    p = dict(profile or {})
    p.setdefault("user_id", user_id)
    return _PROMPT_BLOCKS[get_tone(p, conn)]


def phrase(key: str, profile: dict | None, conn=None, **kw: Any) -> str:
    """``<key>.soft`` / ``.neutral`` / ``.direct`` for the user's voice."""
    return i18n_mod.t(f"{key}.{voice(profile, conn)}", locale=i18n_mod.locale_of(profile), **kw)


# ---------- choice UI (shared with E's onboarding / profile) ----------

def label(tone: str, profile: dict | None) -> str:
    return i18n_mod.t(f"tone.name.{tone}", locale=i18n_mod.locale_of(profile))


def keyboard(profile: dict | None, origin: str = "profile",
             current: str | None = None) -> dict:
    """One button per allowed tone; the current one is marked with ✓."""
    o = ORIGIN_CODE.get(origin, "p")
    rows = []
    for tone in allowed_tones(profile):
        text = label(tone, profile)
        if current and tone == current:
            text = f"✓ {text}"
        rows.append([{"text": text, "callback_data": f"{PREFIX}s:{CODE_OF[tone]}:{o}"}])
    return {"inline_keyboard": rows}


def prompt(profile: dict | None, origin: str = "profile",
           conn=None) -> tuple[str, dict]:
    """("How should I talk to you?" text, keyboard). ``origin``: ``profile`` /
    ``onb`` / ``wellbeing``."""
    current = get_tone(profile, conn) if origin != "onb" else None
    locale = i18n_mod.locale_of(profile)
    text = i18n_mod.t("tone.prompt", locale=locale)
    if not direct_offerable(profile):
        text += "\n\n" + i18n_mod.t("tone.direct_unavailable_note", locale=locale)
    return text, keyboard(profile, origin, current)


def _log(event: str, exc: Exception) -> None:
    try:
        from lib.log import error
        error(event, exc=exc)
    except Exception:
        pass
