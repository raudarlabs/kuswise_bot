"""Two synthetic accounts against one real local API. See scripts/qa_local.py."""
import time

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import billing, database


def main():
    free, paid = e.UID, e.UID + 1
    conn = database.get_conn()
    database.init_db(conn)
    database.init_db(conn, force=True)
    base = m.serve(app)

    def call(uid, action, **body):
        return a.call(base, "tma " + m.init_data(uid), {"action": action, **body})

    for uid in (free, paid):
        e.text("/start", uid=uid)
        e.text("/start", uid=uid)
        a.check("first visit trial", call(uid, "me"), pred=lambda b: b["premium"]["trial"])
        rows = conn.execute("SELECT count(*) FROM billing_grants WHERE user_id=%s AND source='trial'", (uid,))
        assert rows.fetchone()[0] == 1
    conn.execute("UPDATE billing_grants SET starts_at=now()-interval '10 days', "
                 "ends_at=now()-interval '3 days' WHERE source='trial'")
    conn.commit()
    payment = dict(currency="XTR", total_amount=billing.PRICE_MONTH_STARS,
                   invoice_payload=billing.make_payload(billing.PLAN_MONTH, paid),
                   telegram_payment_charge_id="test-qa-charge", is_recurring=True, is_first_recurring=True,
                   subscription_expiration_date=int(time.time()) + 86400)
    from unittest.mock import patch
    with patch.object(billing.PgStore, "insert_grant", side_effect=RuntimeError("forced interruption")):
        try:
            billing.record_successful_payment(conn, paid, payment)
        except RuntimeError:
            pass
        else:
            raise AssertionError("missing interruption")
    assert not billing.PgStore(conn).list_payments(paid)
    assert not billing.PgStore(conn).latest_subscription(paid)
    for expected in ("granted", "duplicate"):
        assert billing.record_successful_payment(conn, paid, payment)["status"] == expected
    a.check("paid access", call(paid, "me"), pred=lambda b: b["premium"]["active"])
    a.check("expired trial", call(free, "me"), pred=lambda b: not b["premium"]["active"])
    a.check("quick log", call(paid, "settings_set", quick_log=True))
    meal = a.check("paid meal", call(paid, "meal_add", text="borscht"))["meal"]
    a.check("no cross-account access", call(free, "meal_get", id=meal["id"]), 404)
    a.check("no cross-account removal", call(free, "meal_delete", id=meal["id"]), 404)
    a.check("free diary still empty", call(free, "day"), pred=lambda b: not b["meals"])
    a.check("back to owner", call(paid, "meal_get", id=meal["id"]))
    a.check("remove free account", call(free, "account_delete", confirm="DELETE"))
    a.check("paid account still active", call(paid, "me"), pred=lambda b: b["premium"]["active"])
    from api import admin_billing
    second = dict(payment, telegram_payment_charge_id="qa-second")
    assert billing.record_successful_payment(conn, paid, second)["status"] == "granted"
    a.check("two renewals", call(paid, "me"), pred=lambda b: b["premium"]["renewing"] == 2)
    transactions = [{"id": "qa-second", "receiver": {"type": "user"}},
                    {"id": "qa-missing", "source": {"type": "user"}}]
    with patch.object(billing, "tg_star_transactions", return_value={
            "ok": True, "result": {"transactions": transactions}}):
        comparison = admin_billing.reconcile(conn)
        assert len(comparison["missing"]) == len(comparison["unrecorded_refunds"]) == 1
    assert billing.record_refunded_payment(conn, paid, second)
    assert not billing.record_refunded_payment(conn, paid, second)
    a.check("refund leaves other subscription", call(paid, "me"),
            pred=lambda b: b["premium"]["paid"] and b["premium"]["renewing"] == 1
            and b["premium"]["subscription_state"] == "active")
    assert not a.FAIL and not e.ERRORS
    conn.close()


if __name__ == "__main__":
    main()
