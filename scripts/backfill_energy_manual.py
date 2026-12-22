#!/usr/bin/env python3
"""One-shot: release calorie targets frozen on 2026-12-22.

Until that day a weigh-in stored the computed norm in ``daily_calorie_target``
only, so the first Mifflin release read the mismatch as a custom target and
could stamp ``energy_manual = TRUE``. ``lib/energy.py`` now recognises rows that
were not stamped yet. This script finds the stamped ones: their target equals
the old workbook norm for a weight from the person's own history.

Only counts by default. Nobody is messaged. Re-running after ``--apply`` finds
nothing.

    python scripts/backfill_energy_manual.py            # read-only count
    python scripts/backfill_energy_manual.py --apply    # restore the calculation
"""
from __future__ import annotations

import argparse
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.config import workbook_targets  # noqa: E402
from lib.database import get_conn, get_profile, update_profile  # noqa: E402

GOALS = ("lose", "maintain", "gain")


def frozen(profile: dict, weights: list[float]) -> bool:
    daily = profile.get("daily_calorie_target")
    age = profile.get("age")
    ages = {age, age - 1} if age else {None}
    return bool(daily) and any(
        daily in workbook_targets({**profile, "weight_kg": w, "goal": g, "age": a})
        for w in weights for g in GOALS for a in ages)


def find(conn) -> tuple[int, list[int]]:
    """(stamped custom targets, user ids among them that were computed)."""
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM user_profiles WHERE energy_manual ORDER BY user_id")
        stamped = [r[0] for r in cur.fetchall()]
    hits = []
    for uid in stamped:
        profile = get_profile(conn, uid) or {}
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT weight_kg FROM weight_history WHERE user_id = %s", (uid,))
            weights = [float(r[0]) for r in cur.fetchall()]
        if profile.get("weight_kg"):
            weights.append(float(profile["weight_kg"]))
        if frozen(profile, weights):
            hits.append(uid)
    return len(stamped), hits


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the fix (default: only count)")
    args = parser.parse_args()
    with get_conn() as conn:
        if not args.apply:
            conn.execute("SET TRANSACTION READ ONLY")
        total, hits = find(conn)
        print(f"custom targets: {total}, frozen by a weigh-in: {len(hits)}")
        if args.apply:
            for uid in hits:
                update_profile(conn, uid, energy_manual=False)
            print(f"released: {len(hits)}")
        else:
            conn.rollback()


if __name__ == "__main__":
    main()
