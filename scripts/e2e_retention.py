"""Exercise exact UTC boundaries using only synthetic records."""
import os
import secrets
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import e2e_smoke as e
from lib import billing, database, privacy


def main():
    conn = database.get_conn()
    database.init_db(conn)
    ids = [e.UID + i for i in range(7)]
    day = datetime(2026, 2, 28, 12, tzinfo=timezone.utc)
    for uid in ids:
        conn.execute("INSERT INTO user_activity(user_id,last_seen_at) VALUES(%s,%s)",
                     (uid, day.replace(year=2024, day=29)))
    conn.commit()

    def run(now, outcome="sent"):
        return privacy.purge_expired(conn, now=now, warn=lambda c, uid: outcome)

    assert run(day - timedelta(seconds=1))["inactive_to_warn"] == 0
    for failure in ("blocked", "failed"):
        assert run(day, failure)["inactive_warned"][failure] == 7
    with patch.object(billing, "premium_status", side_effect=TimeoutError()):
        assert run(day)["inactive_to_warn"] == 0
    print("ok leap day and no false warnings")
    assert run(day)["inactive_warned"]["sent"] == 7
    assert run(day + timedelta(days=30, seconds=-1))["inactive_deleted"] == 0
    privacy.touch_activity(conn, ids[0])
    billing.grant_gift(conn, ids[1], 10)
    last = day + timedelta(days=30)
    with patch.object(billing, "premium_status", side_effect=TimeoutError()):
        assert run(last)["inactive_deleted"] == 0
    assert run(last)["inactive_deleted"] == 5
    assert run(last)["inactive_deleted"] == 0
    print("ok 30 days, activity, premium, unknown access and replay")

    uid = ids[0]
    payment = dict(currency="XTR", total_amount=billing.PRICE_MONTH_STARS,
                   invoice_payload=billing.make_payload(billing.PLAN_MONTH, uid),
                   telegram_payment_charge_id="qa-cancel", is_first_recurring=True, is_recurring=True)
    billing.record_successful_payment(conn, uid, payment)
    with patch.object(billing, "tg_set_subscription_canceled", return_value={"ok": False}):
        assert privacy.delete_user_data(conn, uid)["cancel_pending"]
        assert not conn.execute("SELECT 1 FROM user_activity WHERE user_id=%s", (uid,)).fetchone()
        assert privacy.retry_cancellations(conn)["cleared"] == 0
    with patch.object(billing, "tg_set_subscription_canceled", return_value={"ok": True}):
        assert privacy.retry_cancellations(conn)["cleared"] == 1
        assert privacy.retry_cancellations(conn)["checked"] == 0
    print("ok deletion and durable Stars retry")
    year = dict(currency="XTR", total_amount=billing.PRICE_YEAR_STARS,
                invoice_payload=billing.make_payload(billing.PLAN_YEAR, ids[2]),
                telegram_payment_charge_id="qa-year")
    paid = billing.record_successful_payment(conn, ids[2], year, now=day)
    due = paid["until"] + timedelta(days=14)
    pid = conn.execute("SELECT id FROM billing_payments WHERE user_id=%s", (ids[2],)).fetchone()[0]
    conn.commit()
    conn.execute("SET TRANSACTION READ ONLY")

    def preview(at, status):
        return privacy.preview_stars_refunds(conn, disputes={pid: status}, now=at)

    assert preview(due, (None, None))["unknown"] == 2
    assert preview(due, (True, None))["hold"] == 1
    assert preview(due - timedelta(seconds=1), (False, None))["within_window"] == 1
    assert preview(due, (False, None))["due_for_review"] == 1
    late = due + timedelta(days=40)
    assert preview(due, (False, late))["due_for_review"] == 0
    assert preview(late, (False, late))["due_for_review"] == 1
    conn.rollback()
    print("ok read-only refund review, nonrenewing year, unknown status and late dispute")

    key = secrets.token_hex(32)
    with patch.dict(os.environ, KUSWISE_QA_TRIAL_KEY=key):
        first = day.replace(year=2024, day=29)
        expiry = day.replace(year=2025)
        person = ids[6]
        assert billing.start_trial_if_eligible(conn, person, first)
        billing.grant_gift(conn, person, 2, now=first)
        conn.commit()
        # Simulate a failure after the grant has been removed.
        with patch.object(privacy, "_scrub_cron_runs", side_effect=TimeoutError):
            try:
                privacy._erase(conn, person, now=first)
            except TimeoutError:
                pass
            else:
                raise AssertionError("erasure should have rolled back")
        assert conn.execute("SELECT 1 FROM billing_grants WHERE user_id=%s AND source='trial'",
                            (person,)).fetchone()
        assert not conn.execute("SELECT 1 FROM trial_markers").fetchone()
        privacy._erase(conn, person, now=first)
        privacy._erase(conn, person, now=first + timedelta(days=120))
        assert conn.execute("SELECT source FROM billing_grants WHERE user_id=%s",
                            (person,)).fetchall() == [('gift',)]
        assert conn.execute("SELECT octet_length(pseudonym),expires_at FROM trial_markers").fetchall() == [(32, expiry)]
        assert not billing.start_trial_if_eligible(conn, person, expiry - timedelta(microseconds=1))
        for broken in ("", "bad", secrets.token_hex(32)):
            with patch.dict(os.environ, KUSWISE_QA_TRIAL_KEY=broken):
                try:
                    billing.trial_eligible(conn, person, first)
                except RuntimeError:
                    conn.rollback()
                else:
                    raise AssertionError("lost key must not unlock trial")
        assert privacy.purge_expired(conn, dry_run=True, now=expiry)["trial_markers_due"] == 1
        assert conn.execute("SELECT 1 FROM trial_markers").fetchone()
        assert run(expiry)["trial_markers_due"] == 1
        assert run(expiry)["trial_markers_due"] == 0
        assert billing.start_trial_if_eligible(conn, person, expiry)
        assert not billing.start_trial_if_eligible(conn, person, expiry)
        assert not billing.trial_eligible(conn, uid, expiry)
        # Sign in with Apple gives a new user id after every deletion.
        from lib import apple_login
        claims = {"sub": "qa-apple-sub", "email": None}
        app_id, _ = apple_login.sign_in(conn, claims)
        conn.execute("UPDATE user_profiles SET age=29 WHERE user_id=%s", (app_id,))
        conn.commit()
        assert billing.start_trial_if_eligible(conn, app_id, expiry)
        privacy._erase(conn, app_id, now=expiry)
        second, created = apple_login.sign_in(conn, claims)
        assert created and second != app_id
        assert not billing.start_trial_if_eligible(conn, second, expiry + timedelta(days=30))
        other, _ = apple_login.sign_in(conn, {"sub": "qa-apple-other", "email": None})
        assert billing.start_trial_if_eligible(conn, other, expiry)
        print("ok trial erasure, rollback, exact expiry, key loss and paid account exclusion")
    conn.close()


if __name__ == "__main__":
    main()
