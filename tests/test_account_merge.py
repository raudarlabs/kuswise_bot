"""Joining an Apple-only diary to a Telegram one (lib/account_merge.py). The
moves themselves run on Postgres in scripts/e2e_apple.py."""
from __future__ import annotations

from lib import account_merge as am
from lib import apple_login


def test_every_user_table_has_a_decision():
    groups = [am.RECORDS, am.HEALTH_RECORDS, am.SETTINGS, am.HEALTH_SETTINGS, am.SPECIAL, am.DROPPED]
    named = [t for g in groups for t in g]
    assert len(named) == len(set(named))
    assert set(named) == set(apple_login._data_tables())


def test_health_tables_need_consent():
    from lib import privacy
    free = {*am.RECORDS, *am.SETTINGS}
    assert not free & set(privacy.HEALTH_TABLES)


def test_streak_of_two_diaries():
    # The gap of one diary is filled by the other.
    days = ["2026-12-20", "2026-12-22", "2026-12-21", "2026-12-10"]
    assert am.joined_streak(days, [(1, 1, "2026-12-22"), (1, 2, "2026-12-21")]) == (3, 3, "2026-12-22")
    # A run kept alive by a freeze is longer than the plain days show.
    assert am.joined_streak(["2026-12-22"], [(9, 12, "2026-12-22"), (4, 4, "2026-12-01")]) == (9, 12, "2026-12-22")
    assert am.joined_streak([], [(2, 5, "2026-12-01")]) == (0, 5, None)
