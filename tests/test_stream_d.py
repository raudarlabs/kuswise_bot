"""Stream D — Telegram Stars billing (lib/billing.py, lib/handlers/payments.py).

Fake Telegram updates go through the real handlers (and, where it matters,
through ``api.webhook.process_update``). Storage is an in-memory stand-in
for ``billing.PgStore`` with the same methods and the same uniqueness rules
as the migration (charge id, one trial, one launch gift); the SQL itself is
guarded by source checks at the end. No network: every Bot API call is
recorded instead of sent.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from lib import billing
from lib import i18n
from lib.handlers import payments

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UID = 4242
OTHER = 777
T0 = datetime(2027, 2, 1, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# In-memory store (mirrors PgStore)
# ---------------------------------------------------------------------------

class MemStore:
    def __init__(self):
        self.payments: list[dict] = []
        self.subs: list[dict] = []
        self.grants: list[dict] = []
        self.terms: dict[int, str] = {}
        self.stamps: set = set()
        self.support: list[dict] = []
        self.meals: set[int] = set()
        self.onboarded: list[int] = []

    # payments
    def insert_payment(self, p):
        if any(x["telegram_payment_charge_id"] == p["telegram_payment_charge_id"] for x in self.payments):
            return False
        row = {c: None for c in billing._PAYMENT_COLS}
        row.update(p)
        self.payments.append(row)
        return True

    def get_payment(self, charge_id):
        return next((dict(p) for p in self.payments if p["telegram_payment_charge_id"] == charge_id), None)

    def list_payments(self, user_id):
        return [dict(p) for p in sorted(
            (p for p in self.payments if p["user_id"] == user_id),
            key=lambda p: (p["created_at"], p["telegram_payment_charge_id"]))]

    def set_payment_subscription(self, charge_id, sub_id):
        for p in self.payments:
            if p["telegram_payment_charge_id"] == charge_id:
                p["subscription_id"] = sub_id

    def mark_payment_refunded(self, charge_id, source, at):
        for p in self.payments:
            if p["telegram_payment_charge_id"] == charge_id and p["refunded_at"] is None:
                p["refunded_at"], p["refund_source"] = at, source
                return True
        return False

    # subscriptions
    def insert_subscription(self, s):
        if any(x["first_charge_id"] == s["first_charge_id"] for x in self.subs):
            return None
        row = dict(s, id=len(self.subs) + 1)
        self.subs.append(row)
        return row["id"]

    def get_subscription(self, sub_id):
        return next((dict(s) for s in self.subs if s["id"] == sub_id), None)

    def latest_subscription(self, user_id, payload=None):
        rows = [s for s in self.subs if s["user_id"] == user_id
                and (payload is None or s["invoice_payload"] == payload)]
        rows.sort(key=lambda s: (s["created_at"], s["id"]))
        return dict(rows[-1]) if rows else None

    def update_subscription(self, sub_id, **fields):
        for s in self.subs:
            if s["id"] == sub_id:
                s.update({k: v for k, v in fields.items()
                          if k in ("last_charge_id", "state", "expires_at", "updated_at", "last_event_at")})

    # grants
    def insert_grant(self, g):
        if g.get("charge_id") and any(x.get("charge_id") == g["charge_id"] for x in self.grants):
            return None
        if g["source"] in ("trial", "gift_launch") and any(
                x["user_id"] == g["user_id"] and x["source"] == g["source"] for x in self.grants):
            return None
        row = {c: None for c in billing._GRANT_COLS}
        row.update(g)
        row["id"] = len(self.grants) + 1
        self.grants.append(row)
        return row["id"]

    def live_grants(self, user_id, since):
        return [dict(g) for g in sorted(self.grants, key=lambda g: (g["starts_at"], g["id"]))
                if g["user_id"] == user_id and g["revoked_at"] is None and g["ends_at"] > since]

    def has_grant(self, user_id, source):
        return next((dict(g) for g in self.grants if g["user_id"] == user_id and g["source"] == source), None)

    def revoke_grant_for_charge(self, charge_id, at):
        for g in self.grants:
            if g.get("charge_id") == charge_id and g["revoked_at"] is None:
                g["revoked_at"] = at
                return True
        return False

    def trials_ending_between(self, start, end):
        return [dict(g) for g in self.grants if g["source"] == "trial"
                and g["revoked_at"] is None and start < g["ends_at"] <= end]

    def one_off_grants_ending_between(self, start, end):
        return [dict(g) for g in self.grants if g["source"] == "payment"
                and g.get("subscription_id") is None and g["revoked_at"] is None
                and start < g["ends_at"] <= end]

    # misc
    def terms_version(self, user_id):
        return self.terms.get(user_id)

    def accept_terms(self, user_id, version, at):
        self.terms[user_id] = version

    def stamp_once(self, user_id, stamp, at):
        if (user_id, stamp) in self.stamps:
            return False
        self.stamps.add((user_id, stamp))
        return True

    def add_support(self, user_id, kind, body, at):
        self.support.append({"user_id": user_id, "kind": kind, "body": body})
        return len(self.support)

    def has_meals(self, user_id):
        return user_id in self.meals

    def onboarded_user_ids(self):
        return list(self.onboarded)


class FakeConn:
    def close(self):
        pass

    def rollback(self):
        pass


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now = self.now + timedelta(**kw)


class TG:
    """Records Bot API calls; ``responses[method]`` overrides the reply."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[str, dict] = {}

    def __call__(self, method, payload, timeout=10.0):
        self.calls.append((method, payload))
        if method in self.responses:
            return self.responses[method]
        if method == "createInvoiceLink":
            return {"ok": True, "result": "https://t.me/$invoice-" + str(len(self.calls))}
        return {"ok": True, "result": True}

    def of(self, method):
        return [p for m, p in self.calls if m == method]


@pytest.fixture
def env(monkeypatch):
    store = MemStore()
    clock = Clock(T0)
    tg = TG()
    sent: list[tuple[int, str, dict | None]] = []
    edits: list[tuple[int, int, str, dict | None]] = []
    toasts: list[tuple[str, str | None]] = []
    admin: list[str] = []

    monkeypatch.setenv("FEATURES", "billing=testers")
    monkeypatch.setenv("FEATURE_TESTERS", f"{UID},{OTHER}")
    monkeypatch.setattr(billing, "_store_for", lambda conn: store)
    monkeypatch.setattr(billing, "_now", clock)
    monkeypatch.setattr(billing, "_tg", tg)

    def fake_send(chat_id, text, reply_markup=None):
        if str(chat_id) == "-100":
            admin.append(text)
        else:
            sent.append((chat_id, text, reply_markup))
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(payments, "send_message", fake_send)
    monkeypatch.setattr(payments, "edit_message_text",
                        lambda c, m, t, reply_markup=None: edits.append((c, m, t, reply_markup)) or {"ok": True})
    monkeypatch.setattr(payments, "answer_callback_query",
                        lambda cid, text=None: toasts.append((cid, text)) or {"ok": True})
    monkeypatch.setattr(payments, "get_profile", lambda conn, uid: {"lang": "uk", "tz": "Europe/Kyiv"})
    monkeypatch.setattr(payments, "get_conn", lambda: FakeConn())
    monkeypatch.setattr(payments, "get_checkout_conn", lambda: FakeConn())
    monkeypatch.setattr(payments, "init_db", lambda conn: None)
    monkeypatch.setattr(payments, "set_blocked", lambda conn, uid, flag: None)
    monkeypatch.setattr(payments, "ADMIN_NOTIFY_CHAT_ID", "-100")

    class Env:
        pass

    e = Env()
    e.store, e.clock, e.tg, e.sent, e.edits, e.toasts, e.admin = store, clock, tg, sent, edits, toasts, admin
    e.conn = FakeConn()
    return e


def uk(key, **kw):
    return i18n.t(key, locale="uk", **kw)


# ---------------------------------------------------------------------------
# Fake Telegram updates
# ---------------------------------------------------------------------------

def payment_message(plan="m", uid=UID, charge="ch-1", payload=None, recurring=False,
                    first=False, expires=None, amount=None, currency="XTR"):
    sp = {
        "currency": currency,
        "total_amount": billing.PLANS[plan]["stars"] if amount is None else amount,
        "invoice_payload": payload or f"kw1:{plan}:{uid}:abcd1234",
        "telegram_payment_charge_id": charge,
        "provider_payment_charge_id": "",
    }
    if recurring:
        sp["is_recurring"] = True
    if first:
        sp["is_first_recurring"] = True
    if expires is not None:
        sp["subscription_expiration_date"] = int(expires.timestamp())
    return {"message_id": 10, "from": {"id": uid, "is_bot": False, "first_name": "T"},
            "chat": {"id": uid, "type": "private"}, "date": int(T0.timestamp()),
            "successful_payment": sp}


def first_sub_payment(e, charge="ch-1", payload=None):
    exp = e.clock.now + timedelta(days=30)
    payments.handle_payment_message(e.conn, payment_message(
        "m", charge=charge, payload=payload, recurring=True, first=True, expires=exp))
    return exp


def checkout(plan="m", uid=UID, payer=None, amount=None, currency="XTR", payload=None, lang="uk"):
    return {"pre_checkout_query": {
        "id": "pcq-1",
        "from": {"id": payer or uid, "is_bot": False, "first_name": "T", "language_code": lang},
        "currency": currency,
        "total_amount": billing.PLANS[plan]["stars"] if amount is None else amount,
        "invoice_payload": payload or f"kw1:{plan}:{uid}:abcd1234",
    }}


def callback(data, uid=UID):
    return {"id": "cb-1", "from": {"id": uid, "is_bot": False, "first_name": "T"},
            "message": {"message_id": 55, "chat": {"id": uid, "type": "private"}},
            "data": data}


def command(text, uid=UID):
    return {"message_id": 3, "from": {"id": uid, "is_bot": False, "first_name": "T"},
            "chat": {"id": uid, "type": "private"}, "text": text}


# ---------------------------------------------------------------------------
# is_premium contract
# ---------------------------------------------------------------------------

def test_pause_sales_preserves_existing_rights(env, monkeypatch):
    monkeypatch.delenv("FEATURES", raising=False)
    assert not billing.is_premium(env.conn, UID)
    payments.handle_payment_message(env.conn, payment_message())
    assert billing.is_premium(env.conn, UID)
    assert not billing.is_premium(None, UID)
    assert not billing.is_premium(env.conn, None)


def test_is_premium_fails_closed_on_db_error(env, monkeypatch):
    def boom(conn):
        raise RuntimeError("db down")
    monkeypatch.setattr(billing, "_store_for", boom)
    assert billing.is_premium(env.conn, UID) is False


def test_is_premium_checked_on_every_call_by_end_date(env):
    billing.grant_gift(env.conn, UID, 3)
    assert billing.is_premium(env.conn, UID)
    env.clock.advance(days=3, seconds=1)
    assert not billing.is_premium(env.conn, UID)  # no cron involved


# ---------------------------------------------------------------------------
# pre_checkout_query
# ---------------------------------------------------------------------------

def test_pre_checkout_ok_answers_before_init_db(env, monkeypatch):
    import api.webhook as wh
    monkeypatch.setattr(wh, "get_conn", lambda: pytest.fail("router must not open its connection"))
    monkeypatch.setattr(payments, "init_db", lambda conn: pytest.fail("no migrations"))
    wh.process_update(checkout("y"))
    (ans,) = env.tg.of("answerPreCheckoutQuery")
    assert ans == {"pre_checkout_query_id": "pcq-1", "ok": True}


@pytest.mark.parametrize("kwargs, reason", [
    ({"amount": 1}, "stale"),
    ({"currency": "USD"}, "stale"),
    ({"payload": "garbage"}, "stale"),
    ({"payload": "kw1:z:4242:aa"}, "stale"),
    ({"payer": OTHER}, "other_user"),
])
def test_pre_checkout_rejects_bad_payloads(env, kwargs, reason):
    payments.handle_early_update(checkout("y", **kwargs))
    (ans,) = env.tg.of("answerPreCheckoutQuery")
    assert ans["ok"] is False
    assert ans["error_message"] == uk(f"billing_d.precheckout_{reason}")


def test_pre_checkout_rejected_when_flag_off(env, monkeypatch):
    monkeypatch.setenv("FEATURE_TESTERS", "1")
    payments.handle_early_update(checkout("y"))
    assert env.tg.of("answerPreCheckoutQuery")[0]["ok"] is False


def test_pre_checkout_blocks_second_live_subscription(env):
    first_sub_payment(env)
    payments.handle_early_update(checkout("m"))
    ans = env.tg.of("answerPreCheckoutQuery")[0]
    assert ans["ok"] is False and ans["error_message"] == uk("billing_d.precheckout_already")


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_pre_checkout_db_trouble_still_answers(env, monkeypatch, failures):
    attempts = []
    def connect():
        attempts.append(1)
        if len(attempts) <= failures:
            raise TimeoutError()
        return FakeConn()
    monkeypatch.setattr(payments, "get_checkout_conn", connect)
    monkeypatch.setattr(payments.time, "sleep", lambda seconds: None)
    payments.handle_early_update(checkout("m"))
    assert len(attempts) == min(failures + 1, 3)
    assert env.tg.of("answerPreCheckoutQuery")[0]["ok"] is (failures < 3)


def test_checkout_deadline(env, monkeypatch):
    ticks = iter([0, 0, 6])
    monkeypatch.setattr(payments, "time", type("Clock", (), {"monotonic": lambda: next(ticks)}))
    payments.handle_early_update(checkout("y"))
    assert env.tg.of("answerPreCheckoutQuery")[0]["ok"] is False


def test_paid_oneoff_blocks_all_new_invoices(env):
    payments.handle_payment_message(env.conn, payment_message("y"))
    for plan in ("y", "m"):
        payments.handle_early_update(checkout(plan))
        assert env.tg.of("answerPreCheckoutQuery")[-1]["ok"] is False
    assert not any(b.get("callback_data", "").startswith("pay:b:") for row in
                   payments.premium_screen(env.conn, UID, None)[1]["inline_keyboard"] for b in row)


# ---------------------------------------------------------------------------
# successful_payment, renewals, redelivery
# ---------------------------------------------------------------------------

def test_subscription_payment_grants_premium_until_expiration(env):
    exp = first_sub_payment(env)
    st = billing.premium_status(env.conn, UID)
    assert st["active"] and st["until"] == exp
    assert billing.is_premium(env.conn, UID)
    assert env.store.subs[0]["state"] == "active"
    (chat, text, _), = env.sent
    assert chat == UID and uk("billing_d.telegram_cant_help") in text
    assert exp.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y") in text
    assert any("Payment (new)" in a for a in env.admin)


def test_redelivered_successful_payment_grants_once(env, monkeypatch):
    import api.webhook as wh
    monkeypatch.setattr(wh, "get_conn", lambda: FakeConn())
    for name in ("init_db", "cleanup_stale_pending", "cleanup_stale_analyses", "cleanup_stale_chat"):
        monkeypatch.setattr(wh, name, lambda *a, **k: None)
    exp = T0 + timedelta(days=30)
    update = {"update_id": 1, "message": payment_message(
        "m", charge="ch-dup", recurring=True, first=True, expires=exp)}
    wh.process_update(update)
    wh.process_update(json.loads(json.dumps(update)))  # Telegram retry
    assert len(env.store.payments) == 1
    assert len(env.store.grants) == 1
    assert len(env.store.subs) == 1
    assert len(env.sent) == 1  # thanked once
    assert billing.premium_until(env.conn, UID) == exp


def test_renewal_extends_and_is_idempotent(env):
    exp1 = first_sub_payment(env, charge="ch-1")
    env.clock.now = exp1 + timedelta(minutes=5)  # renewal lands a bit late
    assert billing.is_premium(env.conn, UID)  # grace while renewing
    exp2 = exp1 + timedelta(days=30)
    msg = payment_message("m", charge="ch-2", recurring=True, expires=exp2)
    payments.handle_payment_message(env.conn, msg)
    payments.handle_payment_message(env.conn, msg)
    assert len(env.store.subs) == 1
    sub = env.store.subs[0]
    assert sub["expires_at"] == exp2 and sub["last_charge_id"] == "ch-2"
    assert billing.premium_status(env.conn, UID)["until"] == exp2
    assert not billing.premium_status(env.conn, UID)["in_grace"]
    kyiv = exp2.astimezone(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
    assert sum(1 for _, t, _ in env.sent if t == uk("billing_d.renewed", date=kyiv)) == 1


def test_one_off_year_stacks_after_current_premium(env):
    billing.start_trial_if_eligible(env.conn, UID)
    trial_end = T0 + timedelta(days=billing.TRIAL_DAYS)
    payments.handle_payment_message(env.conn, payment_message("y", charge="ch-y"))
    year = [g for g in env.store.grants if g["charge_id"] == "ch-y"][0]
    assert year["starts_at"] == trial_end
    assert year["ends_at"] == trial_end + timedelta(days=365)
    assert billing.premium_until(env.conn, UID) == year["ends_at"]


def test_unknown_payload_is_recorded_but_grants_nothing(env):
    payments.handle_payment_message(env.conn, payment_message("y", charge="ch-x", payload="other:1"))
    assert len(env.store.payments) == 1 and not env.store.grants
    assert not billing.is_premium(env.conn, UID)
    assert env.sent[0][1] == uk("billing_d.paid_unknown")


def test_payment_recorded_even_for_unfinished_onboarding(env, monkeypatch):
    import api.webhook as wh
    monkeypatch.setattr(wh, "get_conn", lambda: FakeConn())
    for name in ("init_db", "cleanup_stale_pending", "cleanup_stale_analyses", "cleanup_stale_chat"):
        monkeypatch.setattr(wh, name, lambda *a, **k: None)
    monkeypatch.setattr(wh, "get_profile", lambda *a: pytest.fail("payment must not reach onboarding"))
    wh.process_update({"message": payment_message("y", charge="ch-early")})
    assert env.store.payments[0]["telegram_payment_charge_id"] == "ch-early"


# ---------------------------------------------------------------------------
# BotSubscriptionUpdated
# ---------------------------------------------------------------------------

def sub_update(state, payload=f"kw1:m:{UID}:abcd1234"):
    return {"subscription": {"user": {"id": UID, "is_bot": False, "first_name": "T"},
                             "invoice_payload": payload, "state": state}}


def test_canceled_keeps_access_to_paid_end_without_grace(env):
    exp = first_sub_payment(env)
    payments.handle_subscription_update(env.conn, sub_update("canceled")["subscription"])
    assert env.store.subs[0]["state"] == "canceled"
    env.clock.now = exp - timedelta(minutes=1)
    assert billing.is_premium(env.conn, UID)
    env.clock.now = exp + timedelta(minutes=1)
    assert not billing.is_premium(env.conn, UID)


def test_failed_gives_grace_then_ends(env):
    exp = first_sub_payment(env)
    env.clock.now = exp
    payments.handle_subscription_update(env.conn, sub_update("failed")["subscription"])
    assert env.sent[-1][1].startswith("⚠️")
    env.clock.now = exp + timedelta(hours=billing.GRACE_HOURS - 1)
    assert billing.is_premium(env.conn, UID)
    env.clock.now = exp + timedelta(hours=billing.GRACE_HOURS + 1)
    assert not billing.is_premium(env.conn, UID)


def test_subscription_update_via_router_and_unknown_state(env, monkeypatch):
    import api.webhook as wh
    first_sub_payment(env)
    wh.process_update(sub_update("active"))  # same state: no message
    n = len(env.sent)
    wh.process_update(sub_update("paused_someday"))  # unknown state: stored, no crash
    assert env.store.subs[0]["state"] == "paused_someday" and len(env.sent) == n
    wh.process_update(sub_update("canceled", payload="kw1:m:4242:nomatch"))  # unknown sub
    assert env.store.subs[0]["state"] == "paused_someday"


# ---------------------------------------------------------------------------
# /premium, terms, invoices, auto-renew
# ---------------------------------------------------------------------------

def test_premium_command_needs_flag(env, monkeypatch):
    assert payments.handle_command(env.conn, command("/premium"), "/premium", {"lang": "uk"})
    text, kb = env.sent[-1][1], env.sent[-1][2]
    assert uk("billing_d.status_free") in text
    datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert "pay:b:m" in datas and "pay:b:y" in datas and "pay:b:h" not in datas
    monkeypatch.setenv("FEATURE_TESTERS", "1")
    assert payments.handle_command(env.conn, command("/premium"), "/premium", {}) is False


def test_terms_must_be_accepted_before_invoice(env):
    payments.handle_callback(env.conn, callback("pay:b:m"), {"lang": "uk"})
    assert not env.tg.of("createInvoiceLink")
    text, kb = env.edits[-1][2], env.edits[-1][3]
    assert "/terms" in text
    assert kb["inline_keyboard"][0][0]["callback_data"] == "pay:a:m"

    payments.handle_callback(env.conn, callback("pay:a:m"), {"lang": "uk"})
    assert env.store.terms[UID] == billing.TERMS_VERSION
    (inv,) = env.tg.of("createInvoiceLink")
    assert inv["currency"] == "XTR" and inv["provider_token"] == ""
    assert inv["subscription_period"] == 2592000
    assert inv["prices"] == [{"label": uk("billing_d.invoice_label_month"),
                              "amount": billing.PRICE_MONTH_STARS}]
    assert billing.parse_payload(inv["payload"]) == {"plan": "m", "user_id": UID}
    assert len(inv["payload"].encode()) <= 128 and len(inv["title"]) <= 32
    assert env.edits[-1][3]["inline_keyboard"][0][0]["url"].startswith("https://t.me/")


def test_year_invoice_is_one_off(env):
    billing.accept_terms(env.conn, UID)
    payments.handle_callback(env.conn, callback("pay:b:y"), {"lang": "uk"})
    (inv,) = env.tg.of("createInvoiceLink")
    assert "subscription_period" not in inv
    assert inv["prices"][0]["amount"] == billing.PRICE_YEAR_STARS


def test_cancel_and_resume_auto_renew(env):
    exp = first_sub_payment(env)
    payments.handle_callback(env.conn, callback("pay:c"), {"lang": "uk"})
    assert env.edits[-1][3]["inline_keyboard"][0][0]["callback_data"] == "pay:cy"
    payments.handle_callback(env.conn, callback("pay:cy"), {"lang": "uk"})
    (edit,) = env.tg.of("editUserStarSubscription")
    assert edit == {"user_id": UID, "telegram_payment_charge_id": "ch-1", "is_canceled": True}
    assert env.store.subs[0]["state"] == "canceled"
    # Telegram echoes the cancel as BotSubscriptionUpdated: no second message.
    n = len(env.sent)
    payments.handle_subscription_update(env.conn, sub_update("canceled")["subscription"])
    assert len(env.sent) == n
    assert billing.premium_until(env.conn, UID) == exp

    text, kb = payments.premium_screen(env.conn, UID, {"lang": "uk"})
    assert [b["callback_data"] for b in kb["inline_keyboard"][0]] == ["pay:r"]
    payments.handle_callback(env.conn, callback("pay:r"), {"lang": "uk"})
    assert env.tg.of("editUserStarSubscription")[-1]["is_canceled"] is False
    assert env.store.subs[0]["state"] == "active"


def test_cancel_failure_reports_and_keeps_state(env):
    first_sub_payment(env)
    env.tg.responses["editUserStarSubscription"] = {"ok": False, "description": "Bad Request"}
    payments.handle_callback(env.conn, callback("pay:cy"), {"lang": "uk"})
    assert env.store.subs[0]["state"] == "active"
    assert env.edits[-1][2] == uk("billing_d.action_failed")


def test_pay_callbacks_toast_when_flag_off(env, monkeypatch):
    monkeypatch.setenv("FEATURE_TESTERS", "1")
    payments.handle_callback(env.conn, callback("pay:b:m"), {"lang": "uk"})
    assert env.toasts == [("cb-1", uk("billing_d.unavailable"))]
    assert not env.tg.calls


# ---------------------------------------------------------------------------
# Refunds and /paysupport
# ---------------------------------------------------------------------------

def test_self_refund_of_first_payment_within_7_days(env):
    first_sub_payment(env)
    env.clock.advance(days=6)
    payments.handle_callback(env.conn, callback("pay:rf"), {"lang": "uk"})
    assert env.edits[-1][3]["inline_keyboard"][0][0]["callback_data"] == "pay:rfy"
    payments.handle_callback(env.conn, callback("pay:rfy"), {"lang": "uk"})
    assert env.tg.of("refundStarPayment") == [{"user_id": UID, "telegram_payment_charge_id": "ch-1"}]
    assert env.tg.of("editUserStarSubscription")[-1]["is_canceled"] is True
    assert not billing.is_premium(env.conn, UID)
    assert env.store.subs[0]["state"] == "refunded"
    assert env.edits[-1][2] == uk("billing_d.paysupport_refunded", stars=billing.PRICE_MONTH_STARS)
    # Telegram's refunded_payment service message afterwards: silent no-op.
    n = len(env.sent)
    payments.handle_payment_message(env.conn, {
        "from": {"id": UID}, "chat": {"id": UID},
        "refunded_payment": {"currency": "XTR", "total_amount": billing.PRICE_MONTH_STARS,
                             "invoice_payload": f"kw1:m:{UID}:abcd1234",
                             "telegram_payment_charge_id": "ch-1"}})
    assert len(env.sent) == n


def test_refund_after_7_days_goes_to_review(env):
    first_sub_payment(env)
    env.clock.advance(days=8)
    payments.handle_callback(env.conn, callback("pay:rf"), {"lang": "uk"})
    payments.handle_callback(env.conn, callback("pay:rfy"), {"lang": "uk"})
    assert not env.tg.of("refundStarPayment")
    assert env.edits[-1][2] == uk("billing_d.paysupport_refund_review", days=billing.SUPPORT_RESPONSE_DAYS)
    assert env.store.support and env.store.support[0]["kind"] == "refund"
    assert billing.is_premium(env.conn, UID)


def test_refund_only_the_first_payment(env):
    first_sub_payment(env)
    payments.handle_callback(env.conn, callback("pay:rfy"), {"lang": "uk"})
    payments.handle_payment_message(env.conn, payment_message("y", charge="ch-y2"))
    payments.handle_callback(env.conn, callback("pay:rf"), {"lang": "uk"})
    assert len(env.tg.of("refundStarPayment")) == 1
    assert env.edits[-1][2] == uk("billing_d.paysupport_refund_review", days=billing.SUPPORT_RESPONSE_DAYS)


def test_refund_failure_keeps_premium(env):
    first_sub_payment(env)
    env.tg.responses["refundStarPayment"] = {"ok": False, "description": "Bad Request: CHARGE_NOT_FOUND"}
    payments.handle_callback(env.conn, callback("pay:rfy"), {"lang": "uk"})
    assert billing.is_premium(env.conn, UID)
    assert env.store.payments[0]["refunded_at"] is None


def test_refund_by_telegram_revokes_once(env):
    first_sub_payment(env)
    msg = {"from": {"id": UID}, "chat": {"id": UID}, "refunded_payment": {
        "currency": "XTR", "total_amount": billing.PRICE_MONTH_STARS, "invoice_payload": f"kw1:m:{UID}:abcd1234",
        "telegram_payment_charge_id": "ch-1"}}
    payments.handle_payment_message(env.conn, msg)
    payments.handle_payment_message(env.conn, msg)
    assert not billing.is_premium(env.conn, UID)
    assert sum(1 for _, t, _ in env.sent if t.startswith("↩️")) == 1


def test_paysupport_command_and_written_request(env):
    payments.handle_command(env.conn, command("/paysupport"), "/paysupport", {"lang": "uk"})
    text, kb = env.sent[-1][1], env.sent[-1][2]
    assert "@BotSupport" in text
    assert [r[0]["callback_data"] for r in kb["inline_keyboard"]] == ["pay:rf", "pay:w", "pay:x"]
    payments.handle_callback(env.conn, callback("pay:w"), {"lang": "uk"})
    prompt, markup = env.sent[-1][1], env.sent[-1][2]
    assert markup["force_reply"] is True
    reply = {"message_id": 9, "from": {"id": UID, "is_bot": False}, "chat": {"id": UID},
             "text": "charged twice on 1 Feb",
             "reply_to_message": {"message_id": 8, "from": {"id": 1, "is_bot": True}, "text": prompt}}
    assert payments.handle_payment_message(env.conn, reply) is True
    assert env.store.support[-1] == {"user_id": UID, "kind": "message", "body": "charged twice on 1 Feb"}
    assert "#1" in env.admin[-1] and "charged" not in env.admin[-1]  # no user text in the channel
    # An ordinary reply to another bot message is not swallowed.
    other = dict(reply, reply_to_message={"from": {"is_bot": True}, "text": "something else"})
    assert payments.handle_payment_message(env.conn, other) is False


# ---------------------------------------------------------------------------
# Trial, gifts, half-price offer, reminders
# ---------------------------------------------------------------------------

def test_trial_once_and_never_after_payment(env):
    end = billing.start_trial_if_eligible(env.conn, UID)
    assert end == T0 + timedelta(days=7) and billing.is_premium(env.conn, UID)
    assert billing.start_trial_if_eligible(env.conn, UID) is None
    assert billing.start_trial_if_eligible(env.conn, OTHER) is not None
    payments.handle_payment_message(env.conn, payment_message("y", uid=999, charge="ch-z"))
    assert billing.start_trial_if_eligible(env.conn, 999) is None  # flag off anyway
    env.clock.advance(days=7, seconds=1)
    assert not billing.is_premium(env.conn, UID)  # no automatic paid conversion
    assert not env.tg.of("createInvoiceLink")


def test_trial_button_only_after_a_meal(env):
    _, kb = payments.premium_screen(env.conn, UID, {"lang": "uk"})
    assert "pay:t" not in json.dumps(kb)
    env.store.meals.add(UID)
    _, kb = payments.premium_screen(env.conn, UID, {"lang": "uk"})
    assert "pay:t" in json.dumps(kb)
    payments.handle_callback(env.conn, callback("pay:t"), {"lang": "uk"})
    assert billing.premium_status(env.conn, UID)["source"] == "trial"


def test_gift_and_launch_gift_are_stacked_and_once(env):
    env.store.onboarded = [UID, OTHER]
    first_sub_payment(env)
    assert billing.gift_existing_users(env.conn, dry_run=True) == {"dry_run": True, "users": 2, "granted": 0}
    assert billing.gift_existing_users(env.conn, dry_run=False)["granted"] == 2
    assert billing.gift_existing_users(env.conn, dry_run=False)["granted"] == 0
    assert billing.premium_until(env.conn, UID) == T0 + timedelta(days=60)


def test_half_price_offer_only_after_trial_and_once(env):
    billing.start_trial_if_eligible(env.conn, UID)
    assert not billing.half_price_eligible(env.conn, UID)
    env.clock.advance(days=6, hours=1)
    env.store.onboarded = [UID]
    counts = payments.send_due_notifications(env.conn)
    assert counts["sent"] == 1 and "Завтра" in env.sent[-1][1]  # noqa: i18n
    assert payments.send_due_notifications(env.conn)["sent"] == 0
    env.clock.advance(days=1)
    counts = payments.send_due_notifications(env.conn)
    assert counts["sent"] == 1
    assert env.sent[-1][2]["inline_keyboard"][0][0]["callback_data"] == "pay:b:h"
    assert payments.send_due_notifications(env.conn)["sent"] == 0

    billing.accept_terms(env.conn, UID)
    payments.handle_callback(env.conn, callback("pay:b:h"), {"lang": "uk"})
    inv = env.tg.of("createInvoiceLink")[-1]
    assert inv["prices"][0]["amount"] == billing.PRICE_HALF_STARS and "subscription_period" not in inv
    payments.handle_payment_message(env.conn, payment_message("h", charge="ch-h"))
    assert billing.premium_until(env.conn, UID) == env.clock.now + timedelta(days=30)
    assert not billing.half_price_eligible(env.conn, UID)
    payments.handle_early_update(checkout("h"))
    assert env.tg.of("answerPreCheckoutQuery")[-1]["error_message"] == uk("billing_d.precheckout_half_used")


def test_year_ending_reminder(env):
    payments.handle_payment_message(env.conn, payment_message("y", charge="ch-y"))
    env.clock.advance(days=363)
    assert payments.send_due_notifications(env.conn)["sent"] == 1
    assert payments.send_due_notifications(env.conn)["sent"] == 0


# ---------------------------------------------------------------------------
# Wiring, limits, SQL and file-level guards
# ---------------------------------------------------------------------------

def test_router_and_command_wiring():
    with open(os.path.join(ROOT, "api", "webhook.py"), encoding="utf-8") as f:
        wh = f.read()
    early = wh.index("_payments.handle_early_update(update)")
    assert early < wh.index("conn = get_conn()", wh.index("def process_update"))
    assert wh.index("_payments.handle_payment_message") < wh.index("if not _is_allowed(user_id):")
    assert 'data.startswith("pay:")' in wh
    with open(os.path.join(ROOT, "lib", "handlers", "commands.py"), encoding="utf-8") as f:
        assert '"/premium", "/paysupport"' in f.read()


def test_set_webhook_allows_payment_updates():
    import importlib.util
    spec = importlib.util.spec_from_file_location("set_webhook_mod", os.path.join(ROOT, "scripts", "set_webhook.py"))
    src = open(spec.origin, encoding="utf-8").read()
    m = re.search(r"ALLOWED_UPDATES = (\[.*?\])", src, re.S)
    allowed = eval(m.group(1))  # literal list
    for kind in ("message", "callback_query", "pre_checkout_query", "subscription", "my_chat_member"):
        assert kind in allowed
    # guest_message: added by stream J, checked in tests/test_stream_j.py
    assert '"allowed_updates": ALLOWED_UPDATES' in src


def test_callback_data_prefix_and_length():
    with open(os.path.join(ROOT, "lib", "handlers", "payments.py"), encoding="utf-8") as f:
        src = f.read()
    datas = set(re.findall(r'"(pay:[a-z:{}_]*)"', src)) | set(re.findall(r"f\"(pay:[a-z]+:)\{plan\}\"", src))
    assert datas
    for d in datas:
        assert len(d.replace("{plan}", "m").encode()) <= 64


def test_prices_within_telegram_limits():
    assert billing.PLANS["m"]["subscription"] and billing.PLANS["m"]["stars"] <= billing.SUBSCRIPTION_MAX_STARS
    assert billing.SUBSCRIPTION_PERIOD_S == 30 * 24 * 3600
    assert not billing.PLANS["y"]["subscription"] and not billing.PLANS["h"]["subscription"]
    for plan in billing.PLANS:
        assert len(billing.make_payload(plan, 10**12).encode()) <= 128


def test_used_i18n_keys_exist_in_both_languages():
    src = ""
    for rel in ("lib/handlers/payments.py", "api/admin_billing.py"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            src += f.read()
    keys = set(re.findall(r'"(billing_d\.[a-z_]+)"', src))
    keys |= {f"billing_d.precheckout_{r}" for r in ("stale", "unavailable", "other_user", "already", "half_used")}
    keys |= {f"billing_d.invoice_{k}_{p}" for k in ("title", "desc", "label", "ready") for p in ("month", "year", "half")}
    i18n._dictionaries.clear()
    for lang in ("uk", "en"):
        d = i18n._load(lang)
        missing = sorted(k for k in keys if k not in d)
        assert not missing, (lang, missing)
    for lang in ("uk", "en"):
        assert len(i18n.t("billing_d.paysupport_placeholder", locale=lang)) <= 64
        for p in ("month", "year", "half"):
            assert len(i18n.t(f"billing_d.invoice_title_{p}", locale=lang)) <= 32


def test_sql_is_idempotent_by_charge_id():
    with open(os.path.join(ROOT, "lib", "billing.py"), encoding="utf-8") as f:
        src = f.read()
    assert "ON CONFLICT (telegram_payment_charge_id) DO NOTHING RETURNING id" in src
    with open(os.path.join(ROOT, "lib", "migrations", "m160_billing.py"), encoding="utf-8") as f:
        mig = f.read()
    assert "telegram_payment_charge_id TEXT NOT NULL UNIQUE" in mig
    assert "billing_grants_charge_uidx" in mig and "billing_grants_trial_uidx" in mig


class _FakeCursor:
    def __init__(self, log, rows):
        self.log, self.rows, self.description = log, rows, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        self.description = ("x",) if "RETURNING" in sql or sql.lstrip().startswith("SELECT") else None

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return []


class _SqlConn:
    def __init__(self, rows=None):
        self.log, self.rows, self.commits = [], list(rows or []), 0

    def cursor(self):
        return _FakeCursor(self.log, self.rows)

    def commit(self):
        self.commits += 1


def test_pgstore_insert_payment_reports_conflict():
    conn = _SqlConn(rows=[None])
    assert billing.PgStore(conn).insert_payment({"telegram_payment_charge_id": "c", "user_id": 1}) is False
    sql, params = conn.log[0]
    assert sql.startswith("INSERT INTO billing_payments (telegram_payment_charge_id, user_id)")
    assert params == ("c", 1) and conn.commits == 1
    conn = _SqlConn(rows=[(5,)])
    assert billing.PgStore(conn).insert_payment({"telegram_payment_charge_id": "c", "user_id": 1}) is True


def test_admin_billing_fails_closed(monkeypatch):
    import api.admin_billing as ab
    monkeypatch.setattr(ab, "ADMIN_USERNAME", "")
    monkeypatch.setattr(ab, "ADMIN_PASSWORD", "")
    assert not ab._authorized({"Authorization": "Bearer "})
    monkeypatch.setattr(ab, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(ab, "ADMIN_PASSWORD", "pw")
    assert ab._authorized({"Authorization": "Bearer pw"})
    assert not ab._authorized({"Authorization": "Bearer nope"})
    import base64
    good = base64.b64encode(b"admin:pw").decode()
    assert ab._authorized({"Authorization": f"Basic {good}"})
    assert not ab._same_origin({"Origin": "https://evil", "Host": "x.vercel.app"})
    assert ab._same_origin({"Origin": "https://x.vercel.app", "Host": "x.vercel.app"})


def test_admin_billing_render_and_actions(env, monkeypatch):
    import api.admin_billing as ab
    stats = {f"rev_{p}": {"payments": 1, "gross": 250, "refunded": 0, "net": 250, "payers": 1}
             for p in ("7d", "30d", "all")}
    stats.update(now=T0, by_plan=[("m", 1, 250)], active_by_source=[("payment", 1)], active_users=1,
                 subs_renewing=1, subs_failed=0, subs_canceled_live=0, subs_ended_30d=1,
                 subs_canceled_30d=0, churn_30d=0.5, trials=2, trials_converted=1, terms_accepted=1,
                 recent=[(T0, UID, "m", 250, False, None, None, 'ch"<1')],
                 support=[(1, T0, UID, "message", "<b>hi</b>")])
    page = ab.render(stats, "NONCE")
    assert 'nonce="NONCE"' in page and "50.0%" in page and "$3.25" in page
    assert "&lt;b&gt;hi&lt;/b&gt;" in page and 'ch&quot;&lt;1' in page
    monkeypatch.setattr(ab, "get_profile", lambda conn, uid: {"lang": "uk"})
    monkeypatch.setattr(ab, "send_message", lambda *a, **k: {"ok": True})
    status, data = ab.run_action(env.conn, {"action": "gift", "user_id": str(UID), "days": "10"})
    assert status == 200 and billing.is_premium(env.conn, UID)
    assert ab.run_action(env.conn, {"action": "gift", "user_id": "x", "days": "1"})[0] == 400
    assert ab.run_action(env.conn, {"action": "nope"})[0] == 400
    payments.handle_payment_message(env.conn, payment_message("y", charge="ch-adm"))
    status, data = ab.run_action(env.conn, {"action": "refund", "user_id": UID, "charge_id": "ch-adm"})
    assert status == 200 and data["stars"] == billing.PRICE_YEAR_STARS
    assert env.store.payments[-1]["refund_source"] == "admin"


def test_receipt_and_premium_refund_require_confirmation_once(env):
    first_sub_payment(env)
    assert "pay:rf" in json.dumps(env.sent[0][2])
    assert "pay:rf" in json.dumps(payments.premium_screen(env.conn, UID, {"lang": "en"})[1])
    payments.handle_callback(env.conn, callback("pay:rf"), {"lang": "en"})
    assert not env.tg.of("refundStarPayment")
    assert not billing.refund_payment(env.conn, OTHER, "ch-1", "admin")["ok"]
    assert not env.tg.of("refundStarPayment")
    for _ in range(2):
        payments.handle_callback(env.conn, callback("pay:rfy"), {"lang": "en"})
    assert len(env.tg.of("refundStarPayment")) == 1
    assert "pay:rf" not in json.dumps(payments.premium_screen(env.conn, UID, {"lang": "en"})[1])


def test_refund_with_unconfirmed_cancel_warns_and_keeps_trial(env):
    billing.start_trial_if_eligible(env.conn, UID)
    first_sub_payment(env)
    env.tg.responses["editUserStarSubscription"] = {"ok": False, "description": "timeout"}
    payments.handle_callback(env.conn, callback("pay:rfy"), {"lang": "uk"})
    assert uk("billing_d.check_renewal") in env.edits[-1][2]
    assert billing.premium_status(env.conn, UID)["source"] == "trial"
    assert env.store.payments[0]["refunded_at"] is not None


def test_month_only_launch_rejects_old_buttons_and_invoices(env, monkeypatch):
    monkeypatch.setenv("BILLING_MONTH_ONLY", "1")
    profile = {"lang": "en"}
    _, kb = payments.premium_screen(env.conn, UID, profile)
    assert "pay:b:m" in json.dumps(kb)
    for plan in ("y", "h"):
        assert "pay:b:" + plan not in json.dumps(kb)
        payments.handle_callback(env.conn, callback("pay:a:" + plan), profile)
        assert billing.validate_checkout(checkout(plan)["pre_checkout_query"]) == "unavailable"
        assert billing.create_invoice_link(plan, UID, "test", "test", "test") is None
    assert not env.tg.of("createInvoiceLink") and UID not in env.store.terms
    payments.handle_callback(env.conn, callback("pay:a:m"), profile)
    inv, = env.tg.of("createInvoiceLink")
    assert inv["prices"][0]["amount"] == 100
    assert inv["currency"] == "XTR" and inv["subscription_period"] == 2592000


def test_old_trial_callback_before_first_meal_does_not_start_trial(env):
    payments.handle_callback(env.conn, callback("pay:t"), {"lang": "en"})
    assert not billing.is_premium(env.conn, UID)


def test_wrong_refund_event_owner_cannot_revoke_grant(env):
    first_sub_payment(env)
    assert not billing.record_refunded_payment(env.conn, OTHER, {"telegram_payment_charge_id": "ch-1"})
    assert billing.is_premium(env.conn, UID)


def test_trial_starts_on_first_visit_only_for_enabled_users(env, monkeypatch):
    monkeypatch.setenv("FEATURE_TESTERS", str(UID))
    assert not billing.trial_on_visit(env.conn, OTHER)
    assert not billing.trial_on_visit(env.conn, -1)
    assert billing.trial_on_visit(env.conn, UID) == T0 + timedelta(days=7)
    assert not billing.trial_on_visit(env.conn, UID)
    env.clock.advance(days=8)
    assert not billing.trial_on_visit(env.conn, UID)
    assert not billing.is_premium(env.conn, UID)
    monkeypatch.setenv("FEATURE_TESTERS", str(OTHER))
    assert billing.trial_on_visit(env.conn, OTHER) == T0 + timedelta(days=15)


@pytest.mark.parametrize("locale", ["uk", "en"])
def test_launch_offer_and_stale_invoices(env, monkeypatch, locale):
    monkeypatch.setenv("BILLING_MONTH_ONLY", "1")
    profile = {"lang": locale}
    text, kb = payments.premium_screen(env.conn, UID, profile)
    assert "<s>260 ⭐</s>" in text and "160 ⭐" in text and "100 ⭐" in text
    assert "100" in kb["inline_keyboard"][0][0]["text"]
    for amount in [250, 260]:
        payments.handle_early_update(checkout("m", amount=amount))
        assert not env.tg.of("answerPreCheckoutQuery")[-1]["ok"]
    assert billing.validate_checkout(checkout("m", amount=100)["pre_checkout_query"]) is None
    first_sub_payment(env)
    payments.handle_callback(env.conn, callback("pay:rf"), profile)
    assert "100" in env.edits[-1][2]
    payments.handle_callback(env.conn, callback("pay:rfy"), profile)
    assert "100" in env.edits[-1][2]


@pytest.mark.parametrize("locale", ["uk", "en"])
def test_private_month_checkout_combines_plan_and_terms(env, monkeypatch, locale):
    monkeypatch.setenv("BILLING_MONTH_ONLY", "1")
    profile = {"lang": locale}
    payments.handle_command(env.conn, command("/premium"), "/premium", profile)
    _, text, kb = env.sent[-1]
    button = kb["inline_keyboard"][0][0]
    assert "/terms" in text and "/premium" in text and "100" in button["text"]
    assert button["callback_data"] == "pay:a:m"
    assert UID not in env.store.terms and not env.tg.of("createInvoiceLink")
    payments.handle_callback(env.conn, callback(button["callback_data"]), profile)
    assert env.store.terms[UID] == billing.TERMS_VERSION
    assert env.edits[-1][3]["inline_keyboard"][0][0]["url"].startswith("https://t.me/")
    assert len(env.tg.of("createInvoiceLink")) == 1
    payments.handle_callback(env.conn, callback("pay:o"), profile)
    button = env.sent[-1][2]["inline_keyboard"][0][0]
    assert button["url"].startswith("https://t.me/") and "100" in button["text"]
    assert len(env.tg.of("createInvoiceLink")) == 2
    assert not env.store.payments
    first_sub_payment(env)
    payments.handle_command(env.conn, command("/premium"), "/premium", profile)
    assert "pay:c" in json.dumps(env.sent[-1][2])
    assert len(env.tg.of("createInvoiceLink")) == 2


def test_month_checkout_retry_and_keyboard_only(env, monkeypatch):
    monkeypatch.setenv("BILLING_MONTH_ONLY", "1")
    profile = {"lang": "uk"}
    assert "pay:b:m" in json.dumps(payments.premium_screen(env.conn, UID, profile)[1])
    billing.accept_terms(env.conn, UID)
    env.tg.responses["createInvoiceLink"] = {"ok": False}
    payments.handle_command(env.conn, command("/premium"), "/premium", profile)
    assert "pay:b:m" in json.dumps(env.sent[-1][2])
    del env.tg.responses["createInvoiceLink"]
    payments.handle_callback(env.conn, callback("pay:b:m"), profile)
    assert env.edits[-1][3]["inline_keyboard"][0][0]["url"].startswith("https://t.me/")


@pytest.fixture
def public_bot(env, monkeypatch):
    import api.webhook as wh
    monkeypatch.setenv("FEATURES", "billing=on,privacy_cmds=testers,app_ui=on,diary_v2=on")
    monkeypatch.setenv("FEATURE_TESTERS", "999999")
    monkeypatch.setenv("BILLING_MONTH_ONLY", "1")
    monkeypatch.setattr(wh, "get_conn", lambda: env.conn)
    monkeypatch.setattr(wh, "_is_allowed", lambda uid: True)
    monkeypatch.setattr(wh, "_claim", lambda *a: True)
    monkeypatch.setattr(wh, "_reject_cb", lambda *a: pytest.fail("unexpected rejection"))
    for name in ("init_db", "cleanup_stale_pending", "cleanup_stale_analyses", "cleanup_stale_chat",
                 "upsert_user", "get_profile", "handle_start"):
        monkeypatch.setattr(wh, name, lambda *a, **kw: None)
    monkeypatch.setattr(wh._notify, "touch_active", lambda *a: None)
    monkeypatch.setattr(wh, "send_message", lambda *a, **kw: pytest.fail("unexpected Telegram send"))
    return wh


def test_public_bot_first_contact_before_profile_and_repeat_visit(env, public_bot):
    for cmd in ("/terms", "/privacy", "/paysupport"):
        public_bot.process_update({"message": command(cmd)})
        assert "TBD" not in env.sent[-1][1]
    assert "kuswise.com/terms" in env.sent[0][1] and "100" in env.sent[0][1]
    assert "kuswise.com/privacy" in env.sent[1][1]
    assert not env.store.grants
    public_bot.process_update({"message": command("/start")})
    assert billing.premium_until(env.conn, UID) == T0 + timedelta(days=7)
    assert not billing.is_premium(env.conn, OTHER)
    assert uk("billing_d.trial_started", days=7, date="08.02.2027") in env.sent[-1][1]
    env.clock.advance(days=2)
    public_bot.process_update({"message": command("/premium")})
    assert billing.premium_until(env.conn, UID) == T0 + timedelta(days=7)
    assert "pay:a:m" in json.dumps(env.sent[-1][2])
    public_bot.process_update({"callback_query": callback("pay:a:m")})
    assert env.tg.of("createInvoiceLink")[0]["prices"][0]["amount"] == 100
    assert not env.store.payments
    public_bot.process_update({"callback_query": callback("pay:o", OTHER)})
    assert billing.premium_until(env.conn, OTHER) == T0 + timedelta(days=9)
    env.clock.advance(days=8)
    public_bot.process_update({"message": command("/start")})
    assert not billing.is_premium(env.conn, UID)
    assert len(env.store.grants) == 2


def test_miniapp_first_visit_shares_trial_with_chat(env, public_bot, monkeypatch):
    from lib import app_api, targets, database
    monkeypatch.setattr(targets, "for_day", lambda *a: {})
    monkeypatch.setattr(database, "get_streak", lambda *a: {})
    monkeypatch.setattr(database, "get_water_target", lambda *a: 2000)
    monkeypatch.setattr(app_api, "_settings", lambda ctx: {})
    monkeypatch.setattr(app_api, "_history_policy", lambda ctx: (14, 0))
    user = {"id": UID}
    assert not app_api.act_me(app_api.Ctx(env.conn, user, {}, via="bearer"), {})[1]["premium"]["active"]
    ctx = app_api.Ctx(env.conn, user, {}, via="tma")
    _, me = app_api.act_me(ctx, {})
    assert me["premium"]["trial"] and me["features"]["billing"]
    env.clock.advance(days=1)
    assert app_api.act_me(ctx, {})[1]["premium"] == me["premium"]
    public_bot.process_update({"message": command("/premium")})
    assert len(env.store.grants) == 1
    assert billing.premium_until(env.conn, UID) == T0 + timedelta(days=7)


@pytest.mark.parametrize("fail", [True, False])
def test_receipt_ack_after_commit_only(env, monkeypatch, fail):
    import io
    from types import SimpleNamespace
    from api import webhook
    monkeypatch.setattr(webhook, "WEBHOOK_SECRET", "test")
    events = []
    def persist(msg):
        if fail:
            raise RuntimeError()
        events.append("commit")
        return True
    monkeypatch.setattr(payments, "persist_receipt", persist)
    monkeypatch.setattr(payments, "notify_receipt", lambda m, result: events.append("notify"))
    raw = json.dumps({"message": payment_message()}).encode()
    req = SimpleNamespace(headers={"X-Telegram-Bot-Api-Secret-Token": "test", "Content-Length": len(raw)},
                          rfile=io.BytesIO(raw), wfile=io.BytesIO(), send_response=events.append,
                          end_headers=lambda: None, _respond_ok=lambda: events.append(200))
    webhook.handler.do_POST(req)
    assert events == ([503] if fail else ["commit", 200, "notify"])
