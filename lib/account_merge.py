"""Two diaries of one person become one (Apple-only account + Telegram account).

Called by lib/apple_login.py when both sides have meals and the person chose
to keep both. Everything happens in the caller's transaction.

``dst`` (the Telegram account) keeps its settings, norm, sessions and consent.
Records of ``src`` are added to it; where only one value can exist for a day
or a word, ``dst``'s stays. Allergens and conditions are joined: losing one
would be unsafe. Day totals and the streak are worked out again.

Every user table must be in exactly one group below (tests/test_account_merge.py).
"""
from __future__ import annotations

from datetime import date, timedelta

# Records: rows move, except those that would break a unique key of ``dst``.
RECORDS: dict[str, tuple[str, ...]] = {
    "meals": (), "meal_photos": (), "water_logs": (), "corrections": (),
    "saved_recipes": (), "meal_plans": (), "user_memory_facts": (),
    "weight_history": ("health_day",),
    "daily_logs": ("date",),
    "training_marks": ("date",),
    "user_food_aliases": ("alias",),
    "user_ingredient_portions": ("name",),
    "product_labels": ("ean",),
    "dish_choices": ("dish_id",),
}
# The same for health data: only when ``dst`` agrees to keep such data.
HEALTH_RECORDS: dict[str, tuple[str, ...]] = {
    "saved_chats": (), "wellbeing_logs": (),
    "health_days": ("date",), "health_workouts": ("workout_id",),
    "health_nights": ("date",),
}
# One row per person: moves only when ``dst`` has none.
SETTINGS = ("water_prefs", "diary_prefs", "plan_prefs", "routine_prefs", "training_prefs",
            "notify_prefs", "wellbeing_prefs", "insight_prefs", "user_about", "user_growth")
HEALTH_SETTINGS = ("app_plans", "apple_health_links")
# Handled by name in ``merge``.
SPECIAL = ("day_notes", "user_profiles", "user_consents", "user_health_profile", "user_streaks")
# Drafts, queues, counters and one-off stamps: ``src``'s are dropped.
DROPPED = ("pending_photos", "pending_analyses", "chat_sessions", "daily_recommendations",
           "usage_quota", "quota_operations", "habit_digests", "menu_ocr_results", "qa_access",
           "user_activity", "scheduled_jobs", "billing_stamps", "billing_support", "wellbeing_asks",
           "image_route_pending", "insight_tips", "insight_weekly", "report_links", "routine_sent",
           "meal_drafts", "push_tickets", "notify_log", "notify_state", "app_operations")


def _move_rows(cur, table: str, key: tuple[str, ...], src: int, dst: int) -> None:
    if key:
        same = " AND ".join(f"d.{c} = s.{c}" for c in key)
        cur.execute(f"DELETE FROM {table} s USING {table} d WHERE s.user_id = %s "
                    f"AND d.user_id = %s AND {same}", (src, dst))
    cur.execute(f"UPDATE {table} SET user_id = %s WHERE user_id = %s", (dst, src))


def _move_single(cur, table: str, src: int, dst: int) -> None:
    cur.execute(f"UPDATE {table} SET user_id = %s WHERE user_id = %s "
                f"AND NOT EXISTS (SELECT 1 FROM {table} WHERE user_id = %s)", (dst, src, dst))


def _profile(cur, src: int, dst: int) -> None:
    """``dst``'s, unless its setup was never finished and ``src``'s was."""
    cur.execute("SELECT user_id, onboarding_step FROM user_profiles WHERE user_id IN (%s, %s)", (src, dst))
    step = {int(u): s for u, s in cur.fetchall()}
    if step.get(dst) != "done" and step.get(src) == "done":
        cur.execute("DELETE FROM user_profiles WHERE user_id = %s", (dst,))
        cur.execute("UPDATE user_profiles SET user_id = %s WHERE user_id = %s", (dst, src))


def _health_allowed(cur, src: int, dst: int) -> bool:
    """A «no» on ``dst`` stands. Never decided there: ``src``'s «yes» moves over."""
    from lib import privacy
    cur.execute("SELECT user_id, status FROM user_consents WHERE kind = %s AND user_id IN (%s, %s)",
                (privacy.HEALTH, src, dst))
    status = {int(u): s for u, s in cur.fetchall()}
    if status.get(dst) in (None, "prompted") and status.get(src) == privacy.STATUS_GRANTED:
        cur.execute("DELETE FROM user_consents WHERE kind = %s AND user_id = %s", (privacy.HEALTH, dst))
        cur.execute("UPDATE user_consents SET user_id = %s WHERE kind = %s AND user_id = %s",
                    (dst, privacy.HEALTH, src))
        return True
    return status.get(dst) == privacy.STATUS_GRANTED


def _health_profile(cur, src: int, dst: int) -> None:
    from lib import health
    cur.execute("SELECT user_id, allergens, conditions, notes FROM user_health_profile "
                "WHERE user_id IN (%s, %s)", (src, dst))
    rows = {int(r[0]): r for r in cur.fetchall()}
    if src not in rows:
        return
    if dst not in rows:
        cur.execute("UPDATE user_health_profile SET user_id = %s WHERE user_id = %s", (dst, src))
        return
    allergens = list(dict.fromkeys([*(rows[dst][1] or []), *(rows[src][1] or [])]))
    conditions = list(dict.fromkeys([*(rows[dst][2] or []), *(rows[src][2] or [])]))
    own = list(dict.fromkeys(w for uid in (dst, src) for w in health.custom_of({"notes": rows[uid][3]})))
    cur.execute("UPDATE user_health_profile SET allergens = %s, conditions = %s, notes = %s WHERE user_id = %s",
                (allergens, conditions, "\n".join(own), dst))


def _facts(cur, src: int, dst: int) -> None:
    """The same fact is not remembered twice."""
    cur.execute("DELETE FROM user_memory_facts s USING user_memory_facts d WHERE s.user_id = %s "
                "AND d.user_id = %s AND s.kind = d.kind AND lower(trim(s.text)) = lower(trim(d.text))", (src, dst))


def _day_totals(cur, dst: int, days: list[str]) -> None:
    if not days:
        return
    cur.execute("""
        INSERT INTO daily_logs (user_id, date, total_calories, total_protein_g, total_carbs_g,
                                total_fat_g, total_fiber_g, total_sugar_g, summary_sent, created_at)
        SELECT user_id, date, COALESCE(SUM(calories),0), COALESCE(SUM(protein_g),0), COALESCE(SUM(carbs_g),0),
               COALESCE(SUM(fat_g),0), COALESCE(SUM(fiber_g),0), COALESCE(SUM(sugar_g),0), 0, MIN(created_at)
        FROM meals WHERE user_id = %s AND date = ANY(%s) GROUP BY user_id, date
        ON CONFLICT (user_id, date) DO UPDATE SET
          total_calories = EXCLUDED.total_calories, total_protein_g = EXCLUDED.total_protein_g,
          total_carbs_g = EXCLUDED.total_carbs_g, total_fat_g = EXCLUDED.total_fat_g,
          total_fiber_g = EXCLUDED.total_fiber_g, total_sugar_g = EXCLUDED.total_sugar_g
    """, (dst, days))


def joined_streak(days: list[str], rows: list[tuple]) -> tuple[int, int, str | None]:
    """(current, longest, last day) for the joined diary. ``rows``: the stored
    (current, longest, last_log_date) of both sides; they know about freezes,
    the plain run of days does not, so the larger one counts."""
    known = set()
    for d in days:
        try:
            known.add(date.fromisoformat(d))
        except (TypeError, ValueError):
            continue
    if not known:
        return 0, max([int(r[1] or 0) for r in rows], default=0), None
    longest = run = 0
    previous = None
    for d in sorted(known):
        run = run + 1 if previous and d - previous == timedelta(days=1) else 1
        longest, previous = max(longest, run), d
    last = max(known).isoformat()
    current = max([run, *(int(r[0] or 0) for r in rows if r[2] == last)])
    return current, max([longest, current, *(int(r[1] or 0) for r in rows)]), last


def _streak(cur, src: int, dst: int) -> None:
    cur.execute("SELECT current_streak, longest_streak, last_log_date FROM user_streaks "
                "WHERE user_id IN (%s, %s)", (src, dst))
    rows = cur.fetchall()
    if not rows:
        return
    cur.execute("SELECT DISTINCT date FROM meals WHERE user_id = %s", (dst,))
    current, longest, last = joined_streak([r[0] for r in cur.fetchall()], rows)
    _move_single(cur, "user_streaks", src, dst)
    cur.execute("UPDATE user_streaks SET current_streak = %s, longest_streak = %s, last_log_date = %s "
                "WHERE user_id = %s", (current, longest, last, dst))


def merge(cur, src: int, dst: int) -> None:
    """Add ``src``'s diary to ``dst``. What stays under ``src`` is deleted by the caller."""
    cur.execute("SELECT DISTINCT date FROM meals WHERE user_id = %s", (src,))
    days = [r[0] for r in cur.fetchall()]
    _profile(cur, src, dst)
    _facts(cur, src, dst)
    records, settings = dict(RECORDS), list(SETTINGS)
    health = _health_allowed(cur, src, dst)
    cur.execute("UPDATE day_notes SET user_id = %s WHERE user_id = %s" + ("" if health else " AND NOT health"),
                (dst, src))
    if health:
        records.update(HEALTH_RECORDS)
        settings += HEALTH_SETTINGS
        _health_profile(cur, src, dst)
    from lib import product_labels
    product_labels.join(cur, src, dst)
    for table, key in records.items():
        _move_rows(cur, table, key, src, dst)
    # A row with no choices of its own (saving a product makes one) must not hide the other
    # account's settings.
    cur.execute("UPDATE diary_prefs s SET share_products = CASE WHEN s.share_products IS FALSE "
                "OR d.share_products IS FALSE THEN false ELSE coalesce(d.share_products, s.share_products) END "
                "FROM diary_prefs d WHERE s.user_id = %s AND d.user_id = %s", (src, dst))
    cur.execute("DELETE FROM diary_prefs d USING diary_prefs s WHERE s.user_id = %s AND d.user_id = %s "
                "AND num_nonnulls(d.purpose, d.stage, d.goals, d.last_tip_date, d.fix_meal_id, "
                "d.hidden_food_sets) = 0 AND d.hidden_cal_off IS NOT TRUE AND NOT d.quick_log", (src, dst))
    # "Don't share my products" said on either account holds for both.
    cur.execute("UPDATE diary_prefs d SET share_products = false FROM diary_prefs s "
                "WHERE s.user_id = %s AND s.share_products IS FALSE AND d.user_id = %s", (src, dst))
    for table in settings:
        _move_single(cur, table, src, dst)
    # Nights stay only when the account that stays shares sleep.
    cur.execute("DELETE FROM health_nights WHERE user_id = %s AND NOT EXISTS "
                "(SELECT 1 FROM apple_health_links WHERE user_id = %s AND sleep)", (dst, dst))
    # The same for details: the records stay, what was not agreed to goes.
    for table in ("health_days", "health_workouts", "health_nights"):
        cur.execute(f"UPDATE {table} SET detail = NULL WHERE user_id = %s AND detail IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM apple_health_links WHERE user_id = %s AND details)", (dst, dst))
    _day_totals(cur, dst, days)
    _streak(cur, src, dst)
