"""Privacy commands. Export and user deletion are independent of the pilot.

Commands: ``/privacy``, ``/terms``, ``/delete`` (alias ``/delete_my_data``),
``/export``. Callback prefix: ``prv:``.

Wiring (two small blocks marked ``# stream G`` in ``api/webhook.py``):

* ``on_message`` runs for every inbound message before onboarding routing,
  so the commands work even mid-onboarding. It returns True when it
  handled the message.
* ``handle_privacy_callback`` handles ``prv:`` buttons, and
  ``health_consent_gate`` stands in front of the ``/health`` input buttons.

For stream F: call ``lib.privacy.has_health_consent(conn, user_id)`` before
saving a wellbeing note; if False, call ``send_health_consent_prompt`` here
and do not save. Consent texts live in ``lib/i18n/*/privacy_g.json``.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx

from lib import i18n as i18n_mod
from lib import apple_health, privacy
from lib.database import consume_quota, profile_is_complete, set_awaiting_input
from lib.log import error
from lib.telegram_helpers import (
    BASE_URL,
    answer_callback_query,
    edit_message_reply_markup,
    send_chat_action,
    send_message,
)

PREFIX = "prv:"
DELETE_COMMANDS = ("/delete", "/delete_my_data")
COMMANDS = ("/privacy", "/terms", "/export") + DELETE_COMMANDS
EXPORT_DAILY_LIMIT = 3
DELETE_BUTTON_TTL_S = 10 * 60
HEALTH_INPUT_STATES = ("health_allergens", "health_conditions")

# Where a consent prompt came from, so "I agree" can continue that flow.
_ORIGIN_STATE = {"a": "health_allergens", "c": "health_conditions"}
_ORIGIN_PROMPT = {"a": "health.allergens_prompt", "c": "health.conditions_prompt"}


def _t(key: str, profile, **kw) -> str:
    return i18n_mod.t(key, locale=i18n_mod.locale_of(profile), **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _command(text: str) -> str:
    if not text or not text.startswith("/"):
        return ""
    return text.split()[0].split("@")[0].lower()


# ---------- Messages ----------

def on_message(conn, chat_id: int, user_id: int, text: str, profile: dict | None) -> bool:
    """Privacy part of every inbound message. True = handled, stop routing."""
    cmd = _command(text)
    if user_id and cmd in (*DELETE_COMMANDS, "/export"):
        if chat_id == user_id:
            handle_privacy_command(conn, chat_id, user_id, cmd, profile)
        return True
    if not user_id or not privacy.is_enabled(user_id):
        return False
    try:
        privacy.touch_activity(conn, user_id)
    except Exception as exc:
        conn.rollback()
        error("privacy_touch_activity_failed", exc=exc)

    if cmd in COMMANDS:
        handle_privacy_command(conn, chat_id, user_id, cmd, profile)
        return True

    # Health input started before consent existed (or a stale state):
    # never store it without consent.
    state = (profile or {}).get("awaiting_input_type")
    if (state in HEALTH_INPUT_STATES and text and not cmd
            and not privacy.has_health_consent(conn, user_id)):
        set_awaiting_input(conn, user_id, None)
        send_health_consent_prompt(chat_id, profile, origin="a" if state == "health_allergens" else "c")
        return True

    # Pre-2.0 users with a filled health profile: ask once (legal text
    # consent.health.existing_users). The message itself is still handled.
    if cmd != "/start" and profile_is_complete(profile):
        try:
            if privacy.needs_existing_health_prompt(conn, user_id):
                privacy.mark_consent_prompted(conn, user_id)
                send_message(chat_id, _t("consent.health.existing_users", profile),
                             reply_markup=_existing_users_keyboard(profile))
        except Exception as exc:
            conn.rollback()
            error("privacy_existing_prompt_failed", exc=exc)
    return False


def handle_privacy_command(conn, chat_id: int, user_id: int, cmd: str, profile) -> None:
    if cmd == "/privacy":
        send_privacy(conn, chat_id, user_id, profile)
    elif cmd == "/terms":
        from lib import billing
        template = _t("terms.short", profile)
        if not billing.plan_offered(billing.PLAN_YEAR):
            template = "\n".join(line for line in template.splitlines() if "{price_year}" not in line)
        send_message(chat_id, template.format(**privacy.legal_values()))
    elif cmd in DELETE_COMMANDS:
        ts = int(time.time())
        send_message(chat_id, _t("privacy.delete_confirm", profile), reply_markup={
            "inline_keyboard": [
                [_btn(_t("privacy.btn_delete_yes", profile), f"{PREFIX}del:y:{ts}")],
                [_btn(_t("privacy.btn_delete_no", profile), f"{PREFIX}del:n")],
            ]
        })
    elif cmd == "/export":
        send_export(conn, chat_id, user_id, profile)


def send_privacy(conn, chat_id: int, user_id: int, profile) -> None:
    if privacy.has_health_consent(conn, user_id):
        row = [_btn(_t("privacy.btn_revoke", profile), f"{PREFIX}hc:rv")]
    else:
        row = [_btn(_t("privacy.btn_health", profile), f"{PREFIX}hc:ask")]
    text = _t("privacy.short", profile, **privacy.legal_values())
    if apple_health.available(profile, user_id):
        text += "\n\n" + _t("privacy.apple_health", profile)
    send_message(chat_id, text,
                 reply_markup={"inline_keyboard": [row]})


def send_export(conn, chat_id: int, user_id: int, profile) -> None:
    if consume_quota(conn, user_id, "privacy_export") > EXPORT_DAILY_LIMIT:
        send_message(chat_id, _t("privacy.export_quota", profile, limit=EXPORT_DAILY_LIMIT))
        return
    send_chat_action(chat_id, "upload_document")
    try:
        payload = privacy.export_json_bytes(privacy.export_user_data(conn, user_id))
    except Exception as exc:
        conn.rollback()
        error("privacy_export_failed", exc=exc)
        send_message(chat_id, _t("privacy.export_failed", profile))
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    resp = send_document(chat_id, f"kuswise_export_{day}.json", payload,
                         caption=_t("privacy.export_caption", profile))
    if not (isinstance(resp, dict) and resp.get("ok")):
        send_message(chat_id, _t("privacy.export_failed", profile))


def send_document(chat_id: int, filename: str, content: bytes, caption: str = "") -> dict:
    """sendDocument via multipart. Errors are returned, never logged with the
    URL (it carries the bot token)."""
    data = {"chat_id": str(chat_id), "parse_mode": "HTML", "caption": caption[:1024]}
    files = {"document": (filename, content, "application/json")}
    try:
        return httpx.post(f"{BASE_URL}/sendDocument", data=data, files=files, timeout=30).json()
    except Exception:
        return {"ok": False, "error": "send_document failed"}


# ---------- Consent prompts (public for stream F) ----------

def send_health_consent_prompt(chat_id: int, profile, origin: str = "") -> dict:
    """The one-time "health data needs separate consent" message.
    ``origin`` ('a' allergens, 'c' conditions, '' none) lets "I agree"
    continue the flow the user started."""
    sfx = f":{origin}" if origin else ""
    return send_message(chat_id, _t("consent.health.prompt", profile), reply_markup={
        "inline_keyboard": [[
            _btn(_t("consent.health.btn_agree", profile), f"{PREFIX}hc:y{sfx}"),
            _btn(_t("consent.health.btn_not_now", profile), f"{PREFIX}hc:n"),
        ]]
    })


def _existing_users_keyboard(profile) -> dict:
    return {"inline_keyboard": [[
        _btn(_t("consent.health.btn_agree", profile), f"{PREFIX}hc:y"),
        _btn(_t("consent.health.btn_delete_existing", profile), f"{PREFIX}hc:del"),
    ]]}


def health_consent_gate(conn, cb: dict) -> bool:
    """In front of the /health "set allergens / conditions" buttons. True =
    consent missing, prompt sent, the button must not proceed."""
    user_id = cb.get("from", {}).get("id")
    if not user_id or not privacy.is_enabled(user_id):
        return False
    if privacy.has_health_consent(conn, user_id):
        return False
    from lib.database import get_profile
    profile = get_profile(conn, user_id)
    answer_callback_query(cb["id"])
    chat_id = cb.get("message", {}).get("chat", {}).get("id")
    if chat_id:
        origin = "c" if cb.get("data", "").endswith("conditions") else "a"
        send_health_consent_prompt(chat_id, profile, origin=origin)
    return True


# ---------- Callbacks ----------

def handle_privacy_callback(conn, cb: dict) -> None:
    from lib.database import get_profile

    cb_id = cb["id"]
    data = cb.get("data", "")
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    profile = get_profile(conn, user_id)
    deletion = data.startswith(PREFIX + "del:")
    if not chat_id or (deletion and chat_id != user_id) or (not deletion and not privacy.is_enabled(user_id)):
        answer_callback_query(cb_id)
        return

    def clear_buttons():
        if message_id:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})

    parts = data[len(PREFIX):].split(":")
    kind, action = parts[0], (parts[1] if len(parts) > 1 else "")
    arg = parts[2] if len(parts) > 2 else ""
    answer_callback_query(cb_id)

    if kind == "del":
        clear_buttons()
        if action != "y":
            send_message(chat_id, _t("privacy.delete_cancelled", profile))
            return
        if not arg.isdigit() or time.time() - int(arg) > DELETE_BUTTON_TTL_S:
            send_message(chat_id, _t("privacy.delete_expired", profile))
            return
        try:
            counts = privacy.delete_user_data(conn, user_id)
        except Exception as exc:
            error("privacy_delete_failed", exc=exc)
            send_message(chat_id, _t("privacy.delete_failed", profile))
            return
        # The profile is gone; answer in the language they used, drop the
        # reply keyboard so the menu does not suggest a diary that is gone.
        key = "privacy.delete_pending" if counts.get("cancel_pending") else "privacy.delete_done"
        send_message(chat_id, _t(key, profile),
                     reply_markup={"remove_keyboard": True})
        return

    if kind != "hc":
        send_message(chat_id, i18n_mod.t("toast.unknown_action", locale=i18n_mod.locale_of(profile)))
        return

    if action == "ask":
        if privacy.has_health_consent(conn, user_id):
            send_message(chat_id, _t("consent.health.already_granted", profile))
        else:
            send_health_consent_prompt(chat_id, profile)
        return
    if action == "y":
        clear_buttons()
        privacy.grant_health_consent(conn, user_id)
        send_message(chat_id, _t("consent.health.granted", profile))
        if arg in _ORIGIN_STATE:
            set_awaiting_input(conn, user_id, _ORIGIN_STATE[arg])
            send_message(chat_id, _t(_ORIGIN_PROMPT[arg], profile))
        return
    if action == "n":
        clear_buttons()
        privacy.decline_health_consent(conn, user_id)
        send_message(chat_id, _t("consent.health.declined", profile))
        return
    if action == "del":
        clear_buttons()
        privacy.decline_health_consent(conn, user_id, delete_existing=True)
        send_message(chat_id, _t("consent.health.deleted_existing", profile))
        return
    if action == "rv":
        text = _t("consent.health.revoke_confirm", profile)
        if apple_health.link(conn, user_id):
            text += "\n\n" + _t("consent.health.revoke_apple", profile)
        send_message(chat_id, text, reply_markup={
            "inline_keyboard": [
                [_btn(_t("consent.health.btn_revoke_yes", profile), f"{PREFIX}hc:rvy")],
                [_btn(_t("consent.health.btn_revoke_no", profile), f"{PREFIX}hc:rvn")],
            ]
        })
        return
    if action == "rvy":
        clear_buttons()
        privacy.revoke_health_consent(conn, user_id)
        send_message(chat_id, _t("consent.health.revoked", profile))
        return
    if action == "rvn":
        clear_buttons()
        send_message(chat_id, _t("consent.health.kept", profile))
        return
    send_message(chat_id, i18n_mod.t("toast.unknown_action", locale=i18n_mod.locale_of(profile)))
