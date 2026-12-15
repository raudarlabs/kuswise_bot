"""Stream I: "food -> wellbeing" patterns and the "suspicious foods" list
(RELEASE_2_0_PLAN N8, 4.5, 4.10; safety rules in §7).

What it does. For every bad wellbeing mark we look at what the user ate
in the window before it (``LAG_MIN`` .. ``LAG_MAX``). A food becomes a
*pattern* only when, over ``WINDOW_DAYS``:

* the user ate it on at least ``MIN_CASES`` observed days that were
  followed by a bad mark ("cases"),
* those cases are at least ``MIN_SHARE`` of all observed days with that
  food ("3 of 4"), and
* the share is clearly above the user's usual rate of bad days
  (``MIN_LIFT``) — otherwise bread or tea would "cause" everything.

Below the thresholds nothing is shown, only how much more data is needed.
Every pattern carries a confidence level (low / medium / high), plain
words, and the footer from ``legal/uk/disclaimer_wellbeing.md`` ("an
observation, not a conclusion"). We never name an illness.

The window: plan N8 says 2-24 h, but stream F asks "how do you feel?" one
hour after a meal by default (N3) and most reactions (bloating, heartburn,
lactose) show up within 30 min - 2 h. A 2 h lower bound would ignore the
very marks F collects, so the window starts at ``LAG_MIN`` = 15 min.

Data: meals from the diary; wellbeing marks only through stream F's
``lib.wellbeing.notes_for_assistant(conn, user_id, date_from, date_to)``
and only with health consent (``lib.privacy.has_health_consent``). Without
consent or without F's reader the module reads nothing and returns
``status = "no_consent"`` / ``"unavailable"``.
"""
from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from lib import i18n as i18n_mod
from lib.log import error

WINDOW_DAYS = 56            # look back 8 weeks
LAG_MIN = timedelta(minutes=15)
LAG_MAX = timedelta(hours=24)
EPISODE_MERGE = timedelta(hours=3)   # marks this close are one episode
MIN_CASES = 3               # "at least 3 times"
MIN_SHARE = 0.75            # "3 of 4"
MIN_LIFT = 0.25             # share above the user's usual bad-day rate
MIN_DAYS_LOGGED = 14        # days with meals before we say anything
MIN_EPISODES = MIN_CASES    # bad episodes before we say anything
MAX_PATTERNS = 5

STATUS_OK = "ok"                    # patterns found (may be an empty list)
STATUS_NEED_DATA = "need_data"      # not enough data yet
STATUS_NO_CONSENT = "no_consent"
STATUS_UNAVAILABLE = "unavailable"  # stream F's reader is not merged

# Food groups counted next to the single foods: one heartburn after
# "kefir", one after "milk" and one after "cheese" is one dairy pattern.
# Stems, matched at the start of a word of the normalised food name.
GROUPS: dict[str, tuple[str, ...]] = {
    "dairy": ("молок", "молоч", "кефір", "ряжанк", "сир", "сирн", "йогурт", "сметан",  # noqa: i18n
              "вершк", "морозив", "бринз", "моцарел", "пармез", "творог",  # noqa: i18n
              "milk", "kefir", "yogurt", "yoghurt", "cheese", "cream", "ice cream",
              "butter", "mozzarella", "parmesan", "cottage", "latte", "cappuccino"),
    "wheat": ("хліб", "батон", "булк", "макарон", "паст", "спагет", "лаваш", "піц",  # noqa: i18n
              "вареник", "пельмен", "млинц", "печив", "борошн", "круасан", "тіст",  # noqa: i18n
              "bread", "baguette", "bun", "pasta", "spaghetti", "noodle", "pizza",
              "pancake", "cookie", "biscuit", "croissant", "flour", "wheat", "dumpling"),
    "coffee": ("кав", "еспресо", "капучино", "лате", "coffee", "espresso"),  # noqa: i18n
    "legumes": ("квасол", "горох", "нут", "сочевиц", "боб", "соя",  # noqa: i18n
                "bean", "peas", "chickpea", "lentil", "soy", "hummus"),
    "spicy": ("гостр", "чилі", "перець чилі", "хрін", "гірчиц", "аджик",  # noqa: i18n
              "spicy", "chili", "chilli", "jalapeno", "horseradish", "mustard", "sriracha"),
    "fried": ("смажен", "фрі", "чипс", "fried", "fries", "chips", "crisps"),  # noqa: i18n
    "alcohol": ("пиво", "вино", "горілк", "коньяк", "сидр",  # noqa: i18n
                "beer", "wine", "vodka", "whisky", "whiskey", "cider", "cocktail"),
    "sweets": ("цукер", "шоколад", "торт", "тістеч", "солодощ",  # noqa: i18n
               "candy", "chocolate", "cake", "pastry", "dessert"),
}

# Words that start like a group stem but are something else
# (the Ukrainian word for watermelon starts like "coffee", syrup like "cheese").
GROUP_EXCLUDE: tuple[str, ...] = (
    "кавун", "сироп", "пастерн", "пастил", "фрікадел", "тортил", "нутрощ",  # noqa: i18n
    "butternut", "peach", "peanut", "pear", "bunch", "pastrami",
)

# "I feel fine" in a free-text note (when F gives no symptom code).
_OK_RE = re.compile(
    r"^\s*(все\s+ок|усе\s+ок|все\s+добре|усе\s+добре|добре|чудово|норм\w*|ок|"  # noqa: i18n
    r"всё\s+ок|хорошо|отлично|ok|okay|fine|all good|good|great)\s*[.!👍🙂]*\s*$",  # noqa: i18n
    re.IGNORECASE,
)


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(f"insights_i.{key}", locale=locale, **kw)


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def wellbeing_reader():
    """Stream F's ``notes_for_assistant``, or None while it is not merged."""
    try:
        mod = importlib.import_module("lib.wellbeing")
    except Exception:
        return None
    fn = getattr(mod, "notes_for_assistant", None)
    return fn if callable(fn) else None


def is_bad_note(note: dict) -> bool:
    """A mark that says the user felt worse. F's ``symptom`` code wins;
    otherwise the text is read: anything but "all fine" counts."""
    symptom = note.get("symptom") or note.get("kind")
    if isinstance(symptom, str) and symptom:
        return symptom != "ok"
    text = str(note.get("text") or "").strip()
    if not text:
        return False
    try:
        wb = importlib.import_module("lib.wellbeing")
        classify = getattr(wb, "classify", None)
        if callable(classify):
            code = classify(text)
            if isinstance(code, str) and code:
                return code != "ok"
    except Exception:
        pass
    return not _OK_RE.match(text)


def note_time(note: dict, tz) -> datetime | None:
    """Aware datetime of a note from its ``date`` and ``time`` (local)."""
    raw_d = note.get("date")
    try:
        d = raw_d if isinstance(raw_d, date) else date.fromisoformat(str(raw_d)[:10])
    except (TypeError, ValueError):
        return None
    raw_t = note.get("time")
    t = time(12, 0)
    if isinstance(raw_t, time):
        t = raw_t
    elif raw_t:
        try:
            hh, mm = str(raw_t).split(":")[:2]
            t = time(int(hh), int(mm))
        except (TypeError, ValueError):
            pass
    return datetime.combine(d, t, tzinfo=tz or timezone.utc)


def food_keys(meal: dict) -> set[str]:
    """Foods of one meal plus the groups they belong to (``group:<name>``)."""
    from lib.summary import ingredient_names
    names = ingredient_names(meal)
    keys = set(names)
    for name in names:
        words = [w for w in re.split(r"[\s,;/-]+", name)
                 if w and not w.startswith(GROUP_EXCLUDE)]
        for group, stems in GROUPS.items():
            if any(w.startswith(stems) for w in words):
                keys.add(f"group:{group}")
    return keys


# ---------------------------------------------------------------------------
# Analysis — pure
# ---------------------------------------------------------------------------

@dataclass
class Pattern:
    key: str                 # food name or "group:<name>"
    cases: int               # observed days with the food followed by a bad mark
    exposures: int           # observed days with the food
    share: float
    baseline: float
    confidence: str          # low | medium | high
    symptoms: list[str] = field(default_factory=list)

    @property
    def is_group(self) -> bool:
        return self.key.startswith("group:")


@dataclass
class Analysis:
    status: str
    patterns: list[Pattern] = field(default_factory=list)
    days_logged: int = 0
    episodes: int = 0
    days_needed: int = 0
    episodes_needed: int = 0


def _episodes(bad_times: list[tuple[datetime, str]]) -> list[tuple[datetime, list[str]]]:
    out: list[tuple[datetime, list[str]]] = []
    for t, sym in sorted(bad_times, key=lambda x: x[0]):
        if out and t - out[-1][0] <= EPISODE_MERGE:
            if sym and sym not in out[-1][1]:
                out[-1][1].append(sym)
            continue
        out.append((t, [sym] if sym else []))
    return out


def confidence(cases: int, share: float) -> str:
    if cases >= 6 and share >= 0.85:
        return "high"
    if cases >= 4 and share >= 0.8:
        return "medium"
    return "low"


def analyze(meals: list[dict], notes: list[dict], tz=None) -> Analysis:
    """Find patterns. ``meals`` need ``date``, ``created_at`` / ``eaten_at``
    and ingredients; ``notes`` are F's dicts (``date``, ``time``, ``text``,
    maybe ``symptom``, ``severity``)."""
    from lib.summary import meal_time
    meal_days = {str(m.get("date")) for m in meals if m.get("date")}
    bad = []
    for n in notes or []:
        if is_bad_note(n):
            t = note_time(n, tz)
            if t is not None:
                bad.append((t, str(n.get("symptom") or "")))
    episodes = _episodes(bad)
    days_logged = len(meal_days)
    if days_logged < MIN_DAYS_LOGGED or len(episodes) < MIN_EPISODES:
        return Analysis(
            STATUS_NEED_DATA, days_logged=days_logged, episodes=len(episodes),
            days_needed=max(0, MIN_DAYS_LOGGED - days_logged),
            episodes_needed=max(0, MIN_EPISODES - len(episodes)),
        )

    # Observed days: from the first wellbeing note on (before it the user
    # did not mark anything, so "no bad mark" means nothing).
    note_times = [t for t in (note_time(n, tz) for n in notes or []) if t is not None]
    first_note = min(note_times) if note_times else None

    # day -> (foods eaten that day, was the day followed by a bad episode)
    day_foods: dict[str, set[str]] = {}
    day_bad: dict[str, bool] = {}
    day_symptoms: dict[str, set[str]] = {}
    for m in meals:
        t = meal_time(m)
        d = str(m.get("date") or "")
        if t is None or not d:
            continue
        if first_note is not None and t < first_note - LAG_MAX:
            continue
        keys = food_keys(m)
        day_foods.setdefault(d, set()).update(keys)
        for e_time, syms in episodes:
            lag = e_time - t
            if LAG_MIN <= lag <= LAG_MAX:
                day_bad[d] = True
                day_symptoms.setdefault(d, set()).update(s for s in syms if s)
        day_bad.setdefault(d, False)

    observed = list(day_foods)
    if not observed:
        return Analysis(STATUS_OK, days_logged=days_logged, episodes=len(episodes))
    baseline = sum(1 for d in observed if day_bad[d]) / len(observed)

    counts: dict[str, list[int]] = {}
    for d in observed:
        for k in day_foods[d]:
            c = counts.setdefault(k, [0, 0])
            c[0] += 1
            if day_bad[d]:
                c[1] += 1
    found: list[Pattern] = []
    for key, (exposures, cases) in counts.items():
        if cases < MIN_CASES or exposures == 0:
            continue
        share = cases / exposures
        if share < MIN_SHARE or share - baseline < MIN_LIFT:
            continue
        syms: set[str] = set()
        for d in observed:
            if key in day_foods[d] and day_bad[d]:
                syms |= day_symptoms.get(d, set())
        found.append(Pattern(key, cases, exposures, round(share, 2), round(baseline, 2),
                             confidence(cases, share), sorted(syms)))

    # A food inside a group that is itself a pattern with the same cases
    # adds nothing: keep the more specific food only if it is stronger.
    found.sort(key=lambda p: (-p.share, -p.cases, p.is_group, p.key))
    return Analysis(STATUS_OK, patterns=found[:MAX_PATTERNS], days_logged=days_logged,
                    episodes=len(episodes))


# ---------------------------------------------------------------------------
# DB entry point
# ---------------------------------------------------------------------------

def _tz(profile: dict | None):
    try:
        from lib.datehelpers import user_tz
        return user_tz(profile)
    except Exception:
        return timezone.utc


def find_patterns(conn, user_id: int, profile: dict | None, today: date,
                  days: int = WINDOW_DAYS) -> Analysis:
    """Patterns for the user over the last ``days`` days. Reads nothing
    about wellbeing without health consent."""
    from lib.privacy import has_health_consent
    try:
        if not has_health_consent(conn, user_id):
            return Analysis(STATUS_NO_CONSENT)
    except Exception as exc:
        error("patterns_consent_check_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return Analysis(STATUS_NO_CONSENT)
    reader = wellbeing_reader()
    if reader is None:
        return Analysis(STATUS_UNAVAILABLE)
    d_from = today - timedelta(days=days - 1)
    from lib.summary import load_meals
    meals = load_meals(conn, user_id, d_from.isoformat(), today.isoformat())
    notes = list(reader(conn, user_id, d_from, today) or [])
    return analyze(meals, notes, _tz(profile))


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def food_label(key: str, locale: str) -> str:
    if key.startswith("group:"):
        return _t(f"group_{key[6:]}", locale)
    return key


def symptom_label(code: str, locale: str) -> str:
    """Stream F's symptom label when available, else the raw code."""
    try:
        wb = importlib.import_module("lib.wellbeing")
        fn = getattr(wb, "symptom_label", None)
        if callable(fn):
            return fn(code, {"lang": locale})
    except Exception:
        pass
    return code


def pattern_line(p: Pattern, locale: str) -> str:
    import html
    syms = ", ".join(symptom_label(s, locale) for s in p.symptoms[:3] if s)
    after = _t("pattern_after_symptoms", locale, symptoms=html.escape(syms, quote=False)) \
        if syms else _t("pattern_after_generic", locale)
    return _t("pattern_line", locale,
              food=html.escape(food_label(p.key, locale), quote=False),
              cases=p.cases, exposures=p.exposures, after=after,
              confidence=_t(f"confidence_{p.confidence}", locale))


def footer(locale: str) -> str:
    return _t("pattern_footer", locale)


def patterns_block(analysis: Analysis, locale: str) -> str | None:
    """Weekly-review block. None unless there is at least one pattern:
    with too little data we say nothing (RELEASE_2_0_PLAN 4, check of stage 4)."""
    if analysis.status != STATUS_OK or not analysis.patterns:
        return None
    lines = [_t("patterns_title", locale)]
    lines += [pattern_line(p, locale) for p in analysis.patterns]
    lines.append(f"<i>{footer(locale)}</i>")
    return "\n".join(lines)


def suspicious_text(analysis: Analysis, locale: str) -> str:
    """The "suspicious foods" screen (4.10): patterns, or how much data is
    still needed — never a pattern below the thresholds."""
    if analysis.status == STATUS_NO_CONSENT:
        return _t("suspicious_no_consent", locale)
    if analysis.status == STATUS_UNAVAILABLE:
        return _t("suspicious_unavailable", locale)
    if analysis.status == STATUS_NEED_DATA:
        parts = []
        if analysis.days_needed:
            parts.append(_t("need_days", locale, n=analysis.days_needed))
        if analysis.episodes_needed:
            parts.append(_t("need_marks", locale, n=analysis.episodes_needed))
        return _t("suspicious_need_data", locale, need="; ".join(parts))
    if not analysis.patterns:
        return _t("suspicious_none", locale, days=WINDOW_DAYS)
    return "\n\n".join([
        _t("suspicious_title", locale),
        "\n".join(pattern_line(p, locale) for p in analysis.patterns),
        _t("suspicious_explain", locale),
        f"<i>{footer(locale)}</i>",
    ])


def doctor_questions(analysis: Analysis, symptoms: list[str], locale: str,
                     limit: int = 5) -> list[str]:
    """3-5 questions to ask a doctor (N7 "to the doctor"), from templates:
    no model, no diagnosis."""
    qs: list[str] = []
    for p in (analysis.patterns if analysis.status == STATUS_OK else [])[:2]:
        qs.append(_t("q_food", locale, food=food_label(p.key, locale)))
    if symptoms:
        qs.append(_t("q_symptoms", locale, symptoms=", ".join(symptoms[:3])))
    qs.append(_t("q_tests", locale))
    qs.append(_t("q_diet", locale))
    qs.append(_t("q_when_urgent", locale))
    return qs[:max(3, limit)]
