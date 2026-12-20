"""Synthetic receipts only, on the disposable PostgreSQL harness."""
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import e2e_smoke as e
from lib import app_api, apple_login, billing, database, storekit


def main():
    conn = database.get_conn()
    database.init_db(conn)
    uid, other = e.UID, e.UID + 1
    ctx = app_api.Ctx(conn, {"id":uid}, {"age":22}, "bearer")
    prep = {"action":"iap_prepare"}
    assert storekit.action(ctx, prep)[0] == 403
    os.environ["KUSWISE_APPLE_SANDBOX"] = "1"
    with patch.dict(os.environ, VERCEL_ENV="production"):
        assert storekit.action(ctx, prep)[0] == 403
    other_ctx = app_api.Ctx(conn, {"id":other}, {"age":22}, "bearer")
    trial_uid = uid + 2
    database.ensure_profile_row(conn, trial_uid)
    database.update_profile(conn, trial_uid, age=22)
    trial_user = {"id":trial_uid, "first_name":"QA"}
    for via in ("bearer", "tma", "bearer"):
        status, me = app_api.handle(conn, trial_user, {"action":"me"}, via=via)
        assert status == 200 and me["premium"]["trial"] and not me["premium"]["iap_sale"]
        assert me["premium"]["iap_restore"] == (via == "bearer")
    grants = conn.execute("SELECT ends_at-starts_at FROM billing_grants WHERE user_id=%s "
                          "AND source='trial'", (trial_uid,)).fetchall()
    assert len(grants) == 1 and grants[0][0].total_seconds() == 7*86400
    print("ok shared seven-day trial, repeat login and no trial checkout")

    with patch.object(storekit, "verifier"):
        for via, age in (("tma", 22), ("bearer", 17), ("bearer", None)):
            assert storekit.action(app_api.Ctx(conn, {"id":uid}, {"age":age}, via), prep)[0] == 403
        status, config = storekit.action(ctx, prep)
        assert status == 200 and config == storekit.action(ctx, prep)[1]
        assert storekit.action(other_ctx, prep)[1]["account_token"] != config["account_token"]
        print("ok isolation, age, token and bearer session")
        now = int(datetime.now(timezone.utc).timestamp()*1000)
        data = dict(appAccountToken=config["account_token"], transactionId="9001",
                    originalTransactionId="9001", productId=storekit.PRODUCTS[0],
                    bundleId=storekit.BUNDLE, environment="Sandbox", type="Auto-Renewable Subscription",
                    inAppOwnershipType="PURCHASED", purchaseDate=now-60000, expiresDate=now+60000,
                    signedDate=now, revocationDate=None, isUpgraded=False)

        def send(who=ctx, **updates):
            with patch.object(storekit, "_decode", return_value=SimpleNamespace(**{**data, **updates})):
                return storekit.action(who, {"action":"iap_verify","jws":"synthetic"})[0]

        assert send(other_ctx) == 400
        for fields in (dict(appAccountToken=str(uuid4())), dict(environment="Production"),
                       dict(bundleId="wrong"), dict(productId="wrong"), dict(expiresDate=now-90000)):
            assert send(**fields) == 400
        assert send() == send() == 200
        assert storekit.action(ctx, prep)[0] == 409
        assert not billing.trial_eligible(conn, uid)
        assert billing.premium_status(conn, uid)["channel"] == "apple"
        assert conn.execute("SELECT count(*) FROM billing_grants WHERE source='apple'").fetchone()[0] == 1
        print("ok ownership, repeated restore, no second sale or trial")
        renewal = dict(transactionId="9002", productId=storekit.PRODUCTS[1],
                       purchaseDate=now-20000, expiresDate=now+86400000, signedDate=now+100)
        assert send(**renewal) == 200
        assert storekit.renewal_state(conn, uid) is None
        for signed, state in [(now+300, 0), (now+200, 1), (now+300, 0)]:
            info = SimpleNamespace(autoRenewStatus=state, signedDate=signed)
            with patch.object(storekit, "_decode", return_value=(SimpleNamespace(**data),info)):
                assert storekit.notification(conn, "mock") == 200
            assert storekit.renewal_state(conn, uid) is False and billing.is_premium(conn, uid)
        print("ok canceled renewal retains access, stale notices do not override cancellation")
        revoked = SimpleNamespace(**{**data, "revocationDate":now,"signedDate":now+1000})
        with patch.object(storekit, "_decode", return_value=(revoked, None)):
            assert storekit.notification(conn, "mock") == storekit.notification(conn,"mock") == 200
        assert send() == 200 and billing.premium_status(conn, uid)["paid"]
        assert send(**{**renewal,"revocationDate":now,"signedDate":now+1001}) == 200
        assert not billing.premium_status(conn, uid)["active"]
        print("ok renewal, refund, stale delivery and replay")
        assert send(transactionId="9003", expiresDate=now-1) == 200
        assert not billing.premium_status(conn, uid)["active"]
        assert send(transactionId="9004") == 200
        with conn.cursor() as cur:
            apple_login._transfer_rights(cur, uid, other)
        conn.commit()
        assert send(transactionId="9004") == 400
        assert send(other_ctx, transactionId="9004") == 200
        assert billing.premium_status(conn, other)["paid"]
        assert not billing.premium_status(conn, uid)["paid"]
        print("ok expiration, merged ownership and restore")
        payment = dict(currency="XTR", total_amount=billing.PRICE_MONTH_STARS,
                       invoice_payload=billing.make_payload(billing.PLAN_MONTH, other),
                       telegram_payment_charge_id="qa-competing-charge", is_recurring=True,
                       is_first_recurring=True, subscription_expiration_date=now//1000 + 86400)
        assert billing.record_successful_payment(conn, other, payment)["status"] == "granted"
        assert billing.premium_status(conn, other)["channel"] == "both"
        assert storekit.action(other_ctx, prep)[0] == 409
        assert send(other_ctx, transactionId="9004", revocationDate=now, signedDate=now+2000) == 200
        assert billing.premium_status(conn, other)["channel"] == "stars"
        assert storekit.action(other_ctx, prep)[0] == 409
        assert send(other_ctx, transactionId="9005") == 200
        assert billing.record_refunded_payment(conn, other, payment)
        assert billing.premium_status(conn, other)["channel"] == "apple"
        print("ok simultaneous sources, independent refunds and protection against duplicate sale")
    conn.close()


if __name__ == "__main__":
    main()
