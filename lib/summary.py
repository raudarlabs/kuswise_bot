"""Text of the evening summary (the AI end-of-day note).

Ownership (WORKSTREAMS.md): the *schedule* — who gets a summary and when —
belongs to ``api/cron_daily_summary.py`` (stream B). The *content* lives
here so stream I (insights: day score, day breakdown, "remembers
yesterday's advice") can grow it without touching the cron.

Extension point: every provider registered on ``summary.sections``
(``lib/hooks.py``) is called with ``(user_id, day, profile)`` and may return
a text block; non-empty blocks are appended after the AI note, separated by
a blank line. Providers are isolated: one that raises is logged and skipped.
"""
from __future__ import annotations

import importlib

from lib import flags
from lib import hooks
from lib import i18n as i18n_mod
from lib.config import language_for_locale
from lib.database import get_log_for_date, get_meals_for_day
from lib.openai_nutrition import generate_daily_summary

# Modules expected to register ``summary.sections`` providers, with the
# feature flag that gates them. Imported lazily (and only while the flag is
# not fully off) so a provider registers itself before the point is called.
# A module that does not exist yet (its stream is not merged) is skipped.
SECTION_PROVIDER_MODULES: tuple[tuple[str, str], ...] = (
    ("lib.wellbeing", "wellbeing"),   # stream F: wellbeing check-in line
    ("lib.patterns", "insights"),     # stream I: score / day breakdown
)

_loaded_providers = False


def _load_section_providers() -> None:
    global _loaded_providers
    if _loaded_providers:
        return
    _loaded_providers = True
    for module_name, flag in SECTION_PROVIDER_MODULES:
        try:
            if flags.mode(flag) == "off":
                continue
            importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
        except Exception as exc:  # a broken provider must not kill the summary
            try:
                from lib.log import error
                error("summary_provider_import_failed", exc=exc, module=module_name)
            except Exception:
                pass


def extra_sections(user_id: int, day: str, profile: dict) -> list[str]:
    """Text blocks contributed by ``summary.sections`` providers."""
    _load_section_providers()
    blocks = hooks.collect("summary.sections", user_id, day, profile)
    return [b.strip() for b in blocks if isinstance(b, str) and b.strip()]


def build_daily_summary(conn, user_id: int, day: str, profile: dict) -> str:
    """Full evening-summary text for ``user_id`` and local date ``day``.

    ``day`` is the user-local ``YYYY-MM-DD`` the cohort query matched; the
    totals and the meal list are both read for that same day (before
    2026-12 the totals were Kyiv's "today", so a London user's numbers did
    not match their meal list — FIX_PLAN 1.12).
    """
    log = get_log_for_date(conn, user_id, day)
    meals = get_meals_for_day(conn, user_id, day)
    text = generate_daily_summary(
        meals, log, profile,
        language=language_for_locale(i18n_mod.locale_of(profile)),
    )
    extra = extra_sections(user_id, day, profile)
    if extra:
        text = "\n\n".join([text, *extra])
    return text
