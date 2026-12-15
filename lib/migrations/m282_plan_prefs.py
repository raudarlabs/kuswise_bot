"""Stream K (N17): /plan budget mode settings.

``budget_uah_day`` is the daily food budget in hryvnias (NULL or 0 = no
limit). ``budget_trial_used_at`` stamps the one free budget plan a
non-Premium user gets; after it the budget mode asks for Premium.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS plan_prefs (
            user_id BIGINT PRIMARY KEY,
            budget_uah_day INTEGER,
            budget_trial_used_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
