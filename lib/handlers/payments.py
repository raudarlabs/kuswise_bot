"""Telegram Stars payments: /premium, /paysupport, invoices, payment updates.

Stream D. Pausing new purchases keeps receipts and existing rights available.

Entry points wired into the router (``api/webhook.py``, blocks marked
``# stream D``) and the command dispatcher (``lib/handlers/commands.py``):

``handle_early_update(update)``
    ``pre_checkout_query`` and ``subscription`` (BotSubscriptionUpdated).
    Runs before ``init_db``: Telegram cancels a checkout that is not
    answered within 10 s.
``handle_payment_message(conn, message)``
    ``successful_payment`` (first payment and renewals), ``refunded_payment``
    and replies to the /paysupport prompt. Runs before the onboarding gate
    and the allow-list, because a payment must be recorded whoever sent it.
``handle_command(conn, message, cmd, profile)``
    ``/premium`` and ``/paysupport``; False when the flag is off, so the
    dispatcher falls through to "unknown command".
``handle_callback(conn, cb, profile)``
    ``pay:*`` buttons.
``send_due_notifications(conn)``
    Trial / year reminders and the half-price offer; for an hourly cron.

Callback data (all under 64 bytes):
    pay:b:<plan>   buy: terms prompt first, then the invoice link
    pay:a:<plan>   accept the terms, then the invoice link
    pay:c / pay:cy cancel auto-renew (confirm / do it)
    pay:r          resume auto-renew
    pay:t          start the free trial
    pay:rf / pay:rfy  refund the first payment (check / do it)
    pay:w          write to payment support (ForceReply prompt)
    pay:o          open the /premium screen
    pay:x          close
"""
from __future__ import annotations

import html as _html
import time

import psycopg
from datetime import datetime, timedelta, timezone

from lib import billing, flags
from lib import i18n as i18n_mod
from lib.config import ADMIN_NOTIFY_CHAT_ID
from lib.database import get_checkout_conn, get_conn, get_profile, init_db, set_blocked
from lib.datehelpers import user_tz
from lib.log import error, info
from lib.telegram_helpers import answer_callback_query, edit_message_text, is_blocked_response, send_message

_PLAN_KEYS = {
    billing.PLAN_MONTH: "month",
    billing.PLAN_YEAR: "year",
    billing.PLAN_HALF: "half",
}


def _locale(profile) -> str:
    return i18n_mod.locale_of(profile)


def _t(key: str, profile=None, **kw) -> str:
    return i18n_mod.t(key, locale=_locale(profile), **kw)


def _date(dt: datetime | None, profile) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(user_tz(profile or {})).strftime("%d.%m.%Y")


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _notify_admin(text: str) -> None:
    if ADMIN_NOTIFY_CHAT_ID:
        try:
            send_message(int(ADMIN_NOTIFY_CHAT_ID), text)
        except Exception as exc:
            error("billing_admin_notify_failed", exc=exc)


# ---------------------------------------------------------------------------
# Early updates: pre_checkout_query, subscription
# ---------------------------------------------------------------------------

def handle_early_update(update: dict) -> bool:
    if "pre_checkout_query" in update:
        handle_pre_checkout(update["pre_checkout_query"])
        return True
    if "subscription" in update:
        conn = get_conn()
        try:
            init_db(conn)
            handle_subscription_update(conn, update["subscription"])
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return True
    return False


def _checkout_db_reason(query: dict) -> str | None:
    parsed = billing.parse_payload(query.get("invoice_payload"))
    if not parsed:
        return "stale"
    uid = parsed["user_id"]
    deadline = time.monotonic() + 5.8
    for attempt in range(3):
        if deadline - time.monotonic() < 2.1:
            break
        conn = None
        try:
            conn = get_checkout_conn()
            from lib import age_policy
            if flags.is_enabled("age_check", uid) or age_policy.pilot(uid):
                profile = get_profile(conn, uid)
                if age_policy.needs_age(profile, uid) or age_policy.restricted(profile, uid):
                    return "unavailable"
            st = billing.premium_status(conn, uid)
            reason = "already" if st.get("paid") or _renewing(st) else None
            if parsed["plan"] == billing.PLAN_HALF and not billing.half_price_eligible(conn, uid):
                reason = "half_used"
            if time.monotonic() <= deadline:
                return reason
            break
        except (psycopg.OperationalError, TimeoutError):
            if attempt < 2:
                time.sleep(0.05 * (attempt + 1))
        except Exception:
            break
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    error("billing_precheckout_db_failed")
    return "db_failed"


def handle_pre_checkout(query: dict) -> None:
    """Retry short reads only. Never approve an unverified checkout."""
    reason = billing.validate_checkout(query)
    if reason is None:
        reason = _checkout_db_reason(query)
    lang = i18n_mod.normalize_lang((query.get("from") or {}).get("language_code"))
    msg = i18n_mod.t(f"billing_d.precheckout_{reason}", locale=lang) if reason else None
    resp = billing.answer_pre_checkout(query.get("id", ""), reason is None, msg)
    if not resp.get("ok"):
        error("billing_precheckout_answer_failed", description=resp.get("description"))
    info("billing_precheckout", ok=reason is None, reason=reason or "")


def handle_subscription_update(conn, upd: dict) -> None:
    """BotSubscriptionUpdated: ``canceled`` / ``active`` / ``failed`` (more
    may come). Only the state changes here; dates come from payments."""
    uid = (upd.get("user") or {}).get("id")
    if not uid:
        return
    state = upd.get("state") or ""
    sub = billing.apply_subscription_update(conn, uid, upd.get("invoice_payload") or "", state)
    if not sub or sub.get("previous_state") == sub.get("state"):
        return  # unknown, or our own cancel/resume echoed back
    if state not in (billing.STATE_CANCELED, billing.STATE_ACTIVE, billing.STATE_FAILED):
        info("billing_subscription_state_unhandled", state=state[:32])
        return
    profile = get_profile(conn, uid)
    until = _date(sub.get("expires_at"), profile)
    key = {
        billing.STATE_CANCELED: "billing_d.sub_canceled_notice",
        billing.STATE_ACTIVE: "billing_d.sub_resumed_notice",
        billing.STATE_FAILED: "billing_d.sub_failed_notice",
    }[state]
    _send_user(conn, uid, _t(key, profile, date=until, hours=billing.GRACE_HOURS))


# ---------------------------------------------------------------------------
# Payment service messages
# ---------------------------------------------------------------------------

def _support_prompts() -> set[str]:
    return {i18n_mod.t("billing_d.paysupport_write_prompt", locale=lang)
            for lang in i18n_mod.supported_langs()}


def _is_support_reply(message: dict) -> bool:
    reply = message.get("reply_to_message") or {}
    if not (reply.get("from") or {}).get("is_bot"):
        return False
    return (reply.get("text") or "").strip() in _support_prompts()


def handle_payment_message(conn, message: dict) -> bool:
    """True when the message was a payment event (or a /paysupport reply)
    and has been handled."""
    if message.get("successful_payment"):
        _on_successful_payment(conn, message)
        return True
    if message.get("refunded_payment"):
        _on_refunded_payment(conn, message)
        return True
    uid = (message.get("from") or {}).get("id")
    if uid and message.get("text") and _is_support_reply(message) and flags.is_enabled("billing", uid):
        _on_support_text(conn, message)
        return True
    return False


def persist_receipt(message: dict):
    """Commit before acknowledgement. Notifications can wait until after ACK."""
    uid = message["from"]["id"]
    with get_conn() as conn:
        if message.get("successful_payment"):
            return billing.record_successful_payment(conn, uid, message["successful_payment"])
        refund = message["refunded_payment"]
        if not billing._store_for(conn).get_payment(refund["telegram_payment_charge_id"]):
            raise RuntimeError("Refund arrived before payment")
        return billing.record_refunded_payment(conn, uid, refund)


def notify_receipt(message, result):
    with get_conn() as conn:
        if message.get("successful_payment"):
            _on_successful_payment(conn, message, result)
        else:
            _on_refunded_payment(conn, message, result)


def _on_successful_payment(conn, message: dict, res=None) -> None:
    sp = message["successful_payment"]
    uid = message["from"]["id"]
    chat_id = (message.get("chat") or {}).get("id") or uid
    if res is None:
        res = billing.record_successful_payment(conn, uid, sp)
    if res["status"] == "duplicate":
        return  # redelivery: already recorded, already thanked
    profile = get_profile(conn, uid)
    stars = sp.get("total_amount")
    if res["status"] != "granted":
        send_message(chat_id, _t("billing_d.paid_unknown", profile))
        _notify_admin(f"⚠️ Stars payment with unknown payload: {stars}⭐, user {uid}")
        return
    until = _date(res["until"], profile)
    if res["renewal"]:
        send_message(chat_id, _t("billing_d.renewed", profile, date=until))
    else:
        text = _t("billing_d.paid_ok", profile, date=until)
        text += "\n\n" + _t("billing_d.telegram_cant_help", profile)
        kb = None
        if chat_id == uid and _can_refund(conn, uid, sp.get("telegram_payment_charge_id")):
            kb = {"inline_keyboard": [[_btn(_t("billing_d.btn_refund_first", profile), "pay:rf")]]}
        send_message(chat_id, text, reply_markup=kb)
    kind = "renewal" if res["renewal"] else "new"
    _notify_admin(f"⭐ Payment ({kind}): plan {res['plan']}, {stars}⭐, user {uid}")


def _on_refunded_payment(conn, message: dict, changed=None) -> None:
    rp = message["refunded_payment"]
    uid = message["from"]["id"]
    if changed is None:
        changed = billing.record_refunded_payment(conn, uid, rp, source="telegram")
    if not changed:
        return  # we refunded it ourselves (already marked) or a redelivery
    profile = get_profile(conn, uid)
    chat_id = (message.get("chat") or {}).get("id") or uid
    send_message(chat_id, _t("billing_d.refunded_notice", profile, stars=rp.get("total_amount")))
    _notify_admin(f"↩️ Stars refund (by Telegram): {rp.get('total_amount')}⭐, user {uid}")


def _on_support_text(conn, message: dict) -> None:
    uid = message["from"]["id"]
    profile = get_profile(conn, uid)
    req_id = billing.add_support_request(conn, uid, "message", message.get("text") or "")
    send_message(message["chat"]["id"], _t(
        "billing_d.paysupport_received", profile, days=billing.SUPPORT_RESPONSE_DAYS))
    _notify_admin(f"💬 /paysupport request #{req_id} from user {uid} — see /api/admin_billing")


# ---------------------------------------------------------------------------
# /premium and /paysupport
# ---------------------------------------------------------------------------

def visit_chat(conn, user, profile=None, *, show_notice=True):
    """Respond only to the private interaction that started a trial."""
    uid = user.get("id")
    end = billing.trial_on_visit(conn, uid)
    if not end or not show_notice:
        return
    try:
        profile = profile or get_profile(conn, uid) or {"lang": i18n_mod.normalize_lang(user.get("language_code"))}
        send_message(uid, _t("billing_d.trial_started", profile, days=billing.TRIAL_DAYS, date=_date(end, profile)))
    except Exception as exc:
        conn.rollback()
        error("trial_notice_failed", user_id=uid, exc=exc)


def handle_command(conn, message: dict, cmd: str, profile: dict | None) -> bool:
    uid = (message.get("from") or {}).get("id")
    if not flags.is_enabled("billing", uid):
        if conn is None or cmd not in ("/premium", "/paysupport") or not billing.premium_status(conn, uid).get("paid"):
            return False
    chat_id = message["chat"]["id"]
    # Public payment terms must work independently of the privacy tools pilot.
    if cmd == "/terms" and not billing.plan_offered(billing.PLAN_YEAR):
        send_message(chat_id, _t("billing_d.public_terms", profile,
                                 days=billing.TRIAL_DAYS, stars=billing.PRICE_MONTH_STARS,
                                 refund_days=billing.REFUND_WINDOW_DAYS))
        return True
    if cmd == "/privacy" and not flags.is_enabled("privacy_cmds", uid):
        send_message(chat_id, _t("billing_d.privacy_link", profile))
        return True
    if cmd == "/premium":
        text, kb = premium_screen(conn, uid, profile, private_checkout=chat_id == uid)
        send_message(chat_id, text, reply_markup=kb)
        return True
    if cmd == "/paysupport":
        text, kb = paysupport_screen(profile)
        send_message(chat_id, text, reply_markup=kb)
        return True
    return False


def _renewing(st: dict) -> bool:
    """A live Stars subscription that will try to renew (active or failed)."""
    sub = st.get("subscription")
    if not sub or sub.get("state") not in (billing.STATE_ACTIVE, billing.STATE_FAILED):
        return False
    exp = sub["expires_at"]
    exp = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
    return exp + timedelta(hours=billing.GRACE_HOURS) > billing._now()


def _resumable(st: dict) -> bool:
    sub = st.get("subscription")
    if not sub or sub.get("state") != billing.STATE_CANCELED:
        return False
    exp = sub["expires_at"]
    exp = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
    return exp > billing._now()


def _can_refund(conn, uid, charge_id=None):
    if not billing.SELF_SERVE_REFUND:
        return False
    eligibility = billing.refund_eligibility(conn, uid)
    return eligibility["status"] == "eligible" and (
        charge_id is None or eligibility["payment"]["telegram_payment_charge_id"] == charge_id
    )


def premium_screen(conn, uid: int, profile, *, private_checkout: bool = False) -> tuple[str, dict]:
    """Only combine consent and selection when the full offer is shown in private.
    Other callers (e.g. the planner) reuse just the keyboard, without this text.
    """
    st = billing.premium_status(conn, uid)
    sub = st.get("subscription")
    if st["active"] and _renewing(st):
        key = "billing_d.status_sub_failed" if sub["state"] == billing.STATE_FAILED else "billing_d.status_sub_active"
        status = _t(key, profile, date=_date(sub["expires_at"], profile), hours=billing.GRACE_HOURS)
    elif st["active"] and _resumable(st):
        status = _t("billing_d.status_sub_canceled", profile, date=_date(st["until"], profile))
    elif st["active"] and st["source"] == billing.GRANT_TRIAL:
        status = _t("billing_d.status_trial", profile, date=_date(st["until"], profile))
    elif st["active"]:
        status = _t("billing_d.status_until", profile, date=_date(st["until"], profile))
    else:
        status = _t("billing_d.status_free", profile)

    text = "\n\n".join([
        _t("billing_d.screen_title", profile),
        status,
        _t("billing_d.features", profile),
        _t("billing_d.screen_footer", profile),
    ])

    if st.get("channel") in ("apple", "both"):
        text += "\n\n" + _t("billing_d.apple_manage", profile)
    if st.get("renewing", 0) > 1 or st.get("channel") == "both":
        text += "\n\n" + _t("billing_d.overlap", profile)
    if not st.get("paid") and not _renewing(st) and not _resumable(st) and billing.PRICE_MONTH_STARS < billing.BASE_MONTH_STARS:
        text += "\n\n" + _t("billing_d.launch_offer", profile,
                            base=billing.BASE_MONTH_STARS, stars=billing.PRICE_MONTH_STARS,
                            saving=billing.BASE_MONTH_STARS - billing.PRICE_MONTH_STARS)
    rows: list[list[dict]] = []
    if _renewing(st):
        rows.append([_btn(_t("billing_d.btn_cancel_renew", profile), "pay:c")])
    elif _resumable(st):
        rows.append([_btn(_t("billing_d.btn_resume_renew", profile), "pay:r")])
    elif not st.get("paid") and flags.is_enabled("billing", uid):
        if private_checkout and not billing.plan_offered(billing.PLAN_YEAR):
            stars = billing.PRICE_MONTH_STARS
            if not billing.terms_accepted(conn, uid):
                text += "\n\n" + _t("billing_d.checkout_terms", profile, days=billing.REFUND_WINDOW_DAYS)
                rows.append([_btn(_t("billing_d.btn_agree_month", profile, stars=stars), "pay:a:m")])
            else:
                button = _invoice_button(uid, billing.PLAN_MONTH, profile)
                if not button:
                    text += "\n\n" + _t("billing_d.invoice_failed", profile)
                    button = _btn(_t("billing_d.btn_retry", profile), "pay:b:m")
                rows.append([button])
        else:
            rows.append([_btn(_t("billing_d.btn_month", profile, stars=billing.PRICE_MONTH_STARS), "pay:b:m")])
        if billing.plan_offered(billing.PLAN_YEAR):
            rows.append([_btn(_t("billing_d.btn_year", profile, stars=billing.PRICE_YEAR_STARS), "pay:b:y")])
        if billing.half_price_eligible(conn, uid):
            rows.append([_btn(_t("billing_d.btn_half", profile, stars=billing.PRICE_HALF_STARS), "pay:b:h")])
        if not st["active"] and billing.trial_eligible(conn, uid) and billing.has_meals(conn, uid):
            rows.append([_btn(_t("billing_d.btn_trial", profile, days=billing.TRIAL_DAYS), "pay:t")])
    if _can_refund(conn, uid):
        rows.append([_btn(_t("billing_d.btn_refund_first", profile), "pay:rf")])
    return text, {"inline_keyboard": rows}


def paysupport_screen(profile) -> tuple[str, dict]:
    text = _t("billing_d.paysupport_intro", profile, days=billing.SUPPORT_RESPONSE_DAYS)
    contact = billing.support_contact()
    if contact:
        text += "\n\n" + _t("billing_d.paysupport_contact_line", profile, contact=_html.escape(contact))
    kb = {"inline_keyboard": [
        [_btn(_t("billing_d.btn_refund_first", profile), "pay:rf")],
        [_btn(_t("billing_d.btn_write_support", profile), "pay:w")],
        [_btn(_t("billing_d.btn_close", profile), "pay:x")],
    ]}
    return text, kb


# ---------------------------------------------------------------------------
# pay:* callbacks
# ---------------------------------------------------------------------------

def handle_callback(conn, cb: dict, profile: dict | None) -> None:
    uid = cb["from"]["id"]
    data = cb.get("data") or ""
    if not flags.is_enabled("billing", uid) and data not in {
            "pay:c", "pay:cy", "pay:rf", "pay:rfy", "pay:w", "pay:x"}:
        answer_callback_query(cb["id"], _t("billing_d.unavailable", profile))
        return
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id") or uid
    message_id = msg.get("message_id")
    answer_callback_query(cb["id"])

    def show(text: str, kb: dict | None = None) -> None:
        if message_id:
            resp = edit_message_text(chat_id, message_id, text, reply_markup=kb or {"inline_keyboard": []})
            if resp.get("ok"):
                return
        send_message(chat_id, text, reply_markup=kb)

    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    plan = parts[2] if len(parts) > 2 else ""

    if action == "o":
        text, kb = premium_screen(conn, uid, profile, private_checkout=chat_id == uid)
        send_message(chat_id, text, reply_markup=kb)
    elif action == "x":
        show(_t("billing_d.closed", profile))
    elif action in ("b", "a") and plan in billing.PLANS:
        if not billing.plan_offered(plan):
            show(_t("billing_d.action_failed", profile))
            return
        if action == "a":
            billing.accept_terms(conn, uid)
        if not billing.terms_accepted(conn, uid):
            show(_terms_prompt(profile), {"inline_keyboard": [
                [_btn(_t("billing_d.btn_accept_terms", profile), f"pay:a:{plan}")],
                [_btn(_t("billing_d.btn_cancel", profile), "pay:x")],
            ]})
            return
        _offer_invoice(conn, uid, plan, profile, show)
    elif action == "c":
        st = billing.premium_status(conn, uid)
        if not _renewing(st):
            show(_t("billing_d.no_subscription", profile))
            return
        show(_t("billing_d.cancel_confirm", profile, date=_date(st["subscription"]["expires_at"], profile)),
             {"inline_keyboard": [
                 [_btn(_t("billing_d.btn_confirm_cancel", profile), "pay:cy")],
                 [_btn(_t("billing_d.btn_keep", profile), "pay:x")],
             ]})
    elif action in ("cy", "r"):
        res = billing.set_auto_renew(conn, uid, enabled=(action == "r"))
        if not res["ok"]:
            show(_t("billing_d.action_failed", profile))
            return
        sub = res["subscription"]
        key = "billing_d.canceled_ok" if action == "cy" else "billing_d.resumed_ok"
        show(_t(key, profile, date=_date(sub["expires_at"], profile)))
    elif action == "t":
        end = billing.start_trial_if_eligible(conn, uid) if billing.has_meals(conn, uid) else None
        if end:
            show(_t("billing_d.trial_started", profile, days=billing.TRIAL_DAYS, date=_date(end, profile)))
        else:
            show(_t("billing_d.trial_not_available", profile))
    elif action == "rf":
        _refund_check(conn, uid, profile, show)
    elif action == "rfy":
        _refund_do(conn, uid, profile, show)
    elif action == "w":
        send_message(chat_id, _t("billing_d.paysupport_write_prompt", profile), reply_markup={
            "force_reply": True,
            "input_field_placeholder": _t("billing_d.paysupport_placeholder", profile)[:64],
        })
    else:
        show(_t("billing_d.closed", profile))


def _terms_prompt(profile) -> str:
    if not billing.plan_offered(billing.PLAN_YEAR):
        return _t("billing_d.terms_month", profile, price_month=billing.PRICE_MONTH_STARS,
                  refund_days=billing.REFUND_WINDOW_DAYS)
    return _t("billing_d.terms_accept_prompt", profile,
              price_month=billing.PRICE_MONTH_STARS,
              price_year=billing.PRICE_YEAR_STARS,
              refund_days=billing.REFUND_WINDOW_DAYS)


def _offer_invoice(conn, uid: int, plan: str, profile, show) -> None:
    st = billing.premium_status(conn, uid)
    if st.get("paid") or _renewing(st):
        show(_t("billing_d.precheckout_already", profile))
        return
    if plan == billing.PLAN_HALF and not billing.half_price_eligible(conn, uid):
        show(_t("billing_d.precheckout_half_used", profile))
        return
    button = _invoice_button(uid, plan, profile)
    if not button:
        show(_t("billing_d.invoice_failed", profile), {"inline_keyboard": [
            [_btn(_t("billing_d.btn_retry", profile), f"pay:b:{plan}")],
        ]})
        return
    show(_t(f"billing_d.invoice_ready_{_PLAN_KEYS[plan]}", profile, stars=billing.PLANS[plan]["stars"]),
         {"inline_keyboard": [[button]]})


def _invoice_button(uid: int, plan: str, profile) -> dict | None:
    name = _PLAN_KEYS[plan]
    stars = billing.PLANS[plan]["stars"]
    link = billing.create_invoice_link(
        plan, uid,
        title=_t(f"billing_d.invoice_title_{name}", profile),
        description=_t(f"billing_d.invoice_desc_{name}", profile, stars=stars),
        label=_t(f"billing_d.invoice_label_{name}", profile),
    )
    if not link:
        return None
    return {"text": _t("billing_d.btn_pay", profile, stars=stars), "url": link}


def _refund_check(conn, uid: int, profile, show) -> None:
    el = billing.refund_eligibility(conn, uid)
    p = el["payment"]
    if el["status"] == "none":
        show(_t("billing_d.paysupport_no_payments", profile))
    elif el["status"] == "already_refunded":
        show(_t("billing_d.paysupport_already_refunded", profile))
    elif el["status"] == "eligible" and billing.SELF_SERVE_REFUND:
        show(_t("billing_d.paysupport_refund_confirm", profile, stars=p["total_amount"],
                date=_date(p["created_at"], profile)),
             {"inline_keyboard": [
                 [_btn(_t("billing_d.btn_confirm_refund", profile, stars=p["total_amount"]), "pay:rfy")],
                 [_btn(_t("billing_d.btn_cancel", profile), "pay:x")],
             ]})
    else:
        req_id = billing.add_support_request(conn, uid, "refund", "refund request")
        show(_t("billing_d.paysupport_refund_review", profile, days=billing.SUPPORT_RESPONSE_DAYS))
        _notify_admin(f"↩️ Refund request #{req_id} (outside the 7-day rule) from user {uid} — see /api/admin_billing")


def _refund_do(conn, uid: int, profile, show) -> None:
    el = billing.refund_eligibility(conn, uid)
    if el["status"] != "eligible" or not billing.SELF_SERVE_REFUND:
        _refund_check(conn, uid, profile, show)
        return
    p = el["payment"]
    res = billing.refund_payment(conn, uid, p["telegram_payment_charge_id"], source="self")
    if not res["ok"]:
        show(_t("billing_d.action_failed", profile))
        _notify_admin(f"⚠️ Self-serve refund failed for user {uid}: {res['description'][:200]}")
        return
    text = _t("billing_d.paysupport_refunded", profile, stars=res["stars"])
    if res.get("cancel_pending"):
        text += "\n\n" + _t("billing_d.check_renewal", profile)
        _notify_admin(f"⚠️ Check Stars renewal after refund for user {uid}")
    show(text)
    _notify_admin(f"↩️ Self-serve refund: {res['stars']}⭐, user {uid}")


# ---------------------------------------------------------------------------
# Reminders for a cron (stream B owns the schedule)
# ---------------------------------------------------------------------------

def _send_user(conn, uid: int, text: str, reply_markup: dict | None = None) -> str:
    resp = send_message(uid, text, reply_markup=reply_markup)
    if isinstance(resp, dict) and resp.get("ok") is False:
        if is_blocked_response(resp):
            try:
                set_blocked(conn, uid, True)
            except Exception:
                pass
            return "blocked"
        return "failed"
    return "sent"


def send_due_notifications(conn, now: datetime | None = None) -> dict:
    """Send trial / year reminders and the one half-price offer. Idempotent
    (stamped in ``billing_stamps``). Returns counters for the cron result."""
    counts = {"sent": 0, "blocked": 0, "failed": 0}
    for n in billing.due_notifications(conn, now):
        uid = n["user_id"]
        profile = get_profile(conn, uid)
        date = _date(n["until"], profile)
        if n["kind"] == "half_offer":
            text = _t("billing_d.half_offer", profile, stars=billing.PRICE_HALF_STARS,
                      full=billing.PRICE_MONTH_STARS)
            kb = {"inline_keyboard": [[_btn(_t("billing_d.btn_half", profile, stars=billing.PRICE_HALF_STARS), "pay:b:h")]]}
        else:
            key = "billing_d.trial_ending" if n["kind"] == "trial_ending" else "billing_d.year_ending"
            text = _t(key, profile, date=date)
            kb = {"inline_keyboard": [[_btn(_t("billing_d.btn_open_premium", profile), "pay:o")]]}
        from lib import notify
        kind = "offer" if n["kind"] == "half_offer" else "billing"
        outcome = notify.deliver(conn, uid, kind, text, kb, profile=profile,
                                 send_fn=lambda: _send_user(conn, uid, text, kb))
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts
