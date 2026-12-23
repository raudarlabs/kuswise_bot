"""Vercel serverless handler for Telegram webhook updates."""
import hmac
import html as _html
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.config import (
    WEBHOOK_SECRET,
    ALLOWED_USER_IDS,
    ADMIN_NOTIFY_CHAT_ID,
    macro_gram_targets,
    language_for_locale,
    recalc_prompt,
)
from lib import config as config_mod
from lib.database import (
    consume_quota,
    get_conn,
    init_db,
    upsert_user,
    save_pending_photo,
    save_pending_text,
    pop_pending_entry,
    cleanup_stale_pending,
    cleanup_stale_analyses,
    save_pending_analysis,
    get_pending_analysis,
    pop_pending_analysis,
    set_awaiting_manual,
    save_meal,
    upsert_daily_log_from_meal,
    get_today_log,
    get_history,
    get_meals_for_day,
    delete_meal,
    recalc_daily_log,
    get_chat_history,
    append_chat_message,
    cleanup_stale_chat,
    get_log_for_date,
    get_profile,
    ensure_profile_row,
    update_profile,
    profile_is_complete,
    reset_onboarding,
    toggle_favorite,
    set_favorite,
    get_meal_by_id,
    get_recent_meals,
    get_favorites,
    clone_meal_for_today,
    add_water,
    remove_last_water_today,
    get_water_today,
    get_water_target,
    set_water_target,
    upsert_water_target_from_profile,
    insert_weight,
    set_awaiting_input,
    set_nudge_optout,
    count_chat_messages,
    clear_chat_history,
    save_recipe,
    list_recipes,
    get_recipe,
    delete_recipe,
)
from lib.telegram_helpers import (
    send_message,
    send_photo,
    answer_callback_query,
    get_file_bytes,
    edit_message_text,
    edit_message_reply_markup,
    send_chat_action,
    meal_type_keyboard,
    moderation_keyboard,
    alternates_keyboard,
    scanner_inline_keyboard,
    menu_log_keyboard,
    plan_pantry_keyboard,
    plan_day_keyboard,
    suggest_followup_keyboard,
    meals_list_keyboard,
    main_menu_keyboard,
    dashboard_inline_keyboard,
    set_chat_menu_button,
    set_my_commands,
    sex_keyboard,
    gym_keyboard,
    goal_keyboard,
    confirm_calories_keyboard,
    profile_edit_keyboard,
    profile_goal_keyboard,
    goals_edit_keyboard,
    cancel_only_keyboard,
    recent_meals_keyboard,
    meal_logged_actions_keyboard,
    undo_relog_keyboard,
    water_keyboard,
    water_goal_keyboard,
    tz_keyboard,
    health_menu_keyboard,
    language_keyboard,
    lang_confirm_keyboard,
    nudge_optout_keyboard,
    ai_menu_keyboard,
)
from lib.openai_vision import (
    analyze_photo,
    analyze_text,
    normalize_candidates,
    is_ambiguous,
    candidate_to_analysis,
    analyze_menu,
    extract_pantry_from_photo,
)
from lib.openai_voice import transcribe_voice
from lib.openai_nutrition import suggest_meal
from lib.openai_chat import ask_chat, ask_chat_with_photo
from lib.log import setup_sentry, http_handler, error
from lib.formatters import (
    welcome_message,
    help_message,
    format_today_progress,
    format_streak_summary,
    format_yesterday,
    format_history,
    format_day_detail,
    format_meal_logged,
    format_meal_preview,
    format_new_user_notification,
    format_alternates_intro,
    format_aliases,
    # BARCODE_*, MENU_* migrated to lib/i18n keys (F-2b Phase 3).
    # Use _t("barcode.foo", profile) / _t("menu.foo", profile) at call sites.
    format_menu_dishes_intro,
    format_menu_dish_row,
    # PLAN_* migrated to lib/i18n keys (F-2b Phase 3 + Chunk 4 — plan.*)
    format_meal_plan_day,
    # FRIDGE_*, SUGGEST_VARIATION_HINT migrated to lib/i18n (F-2b Phase 3 — fridge.*)
    format_meals_list,
    format_profile,
    format_recommendation,
    # Bulk error/prompt/weight constants migrated to lib/i18n (F-2b Chunk 3).
    # Use _t("section.key", profile) at call sites.
    btn_label,
    menu_button_labels,
    button_text_to_command,
    format_water,
    format_meal_list_entry,
    # FAV_*, RECENT_EMPTY_LIST, RELOG_*, UNDO_*, WATER_* migrated to
    # lib/i18n keys (F-2b Chunk 4b) — favorite.* / relog.* / undo.* / water.*
    # TARGET_WEIGHT_* migrated to lib/i18n keys (F-2b Phase 3 — target_weight.*)
    # WEEKLY_DELTA_* + GOALS_* migrated to lib/i18n (F-2b Phase 3 — goals.*)
    format_goals,
    format_projection_line,
    # ONBOARDING_TZ_* + TIMEZONE_* migrated to lib/i18n (F-2b Phase 2/3 — timezone.*)
)
from lib.datehelpers import is_valid_tz, now_user, today_str_user
from lib.database import (
    get_health_profile,
    set_health_allergens,
    set_health_conditions,
    clear_health_profile,
    get_streak,
    update_streak_for_meal,
    get_weight_history,
    save_menu_ocr_result,
    get_menu_ocr_result,
    save_meal_plan,
    get_meal_plan,
    get_meals_in_range,
    safe_rollback,
    claim_update,
    cleanup_service_tables,
    expire_input_state_if_stale,
    set_blocked,
)
from lib import goals as goals_mod
from lib import personalization as personalization_mod
from lib import off as off_mod
from lib import mealplan as mealplan_mod
from lib import recap as recap_mod
from lib.health import (
    ALLERGENS as HEALTH_ALLERGENS,
    CONDITIONS as HEALTH_CONDITIONS,
    addendum_for_profile,
    is_clear_keyword,
    parse_csv as parse_health_csv,
    render_labels as render_health_labels,
)
from lib import i18n as i18n_mod, ui_sync, billing
from lib.bot_commands import build_commands

# Handlers live in lib/handlers/ (2.0 foundation); re-exported so
# `api.webhook.<name>` keeps working for the dispatchers, tests and scripts.
from lib.handlers.common import (  # noqa: E402,F401
    _t,
    _is_allowed,
    DAILY_QUOTAS,
    _enforce_quota,
    _INTENT_QUESTION_PREFIXES,
    _is_reply_to_ask_prompt,
    ask_prompts,
    _classify_ai_intent,
    _VALID_GYM_FREQ,
    _VALID_GOALS,
    _TEXT_INPUT_STATES,
    _reject_cb,
    _parse_int,
    _parse_float,
    _meal_to_analysis,
    MAX_PHOTO_BYTES,
    _send_analysis_preview,
    _meal_type_by_local_hour,
    _goal_label,
)
from lib.handlers.onboarding import (  # noqa: E402,F401
    handle_start,
    _enter_onboarding_first_question,
    _finalize_onboarding,
    _notify_admin_new_user,
    handle_onboarding_text,
    handle_onboarding_callback,
)
from lib.handlers.profile import (  # noqa: E402,F401
    handle_timezone_callback,
    handle_timezone_input,
    _send_health_menu,
    handle_health_callback,
    handle_language_callback,
    handle_nudge_callback,
    handle_health_input,
    handle_water_target_input,
    handle_target_weight_input,
    handle_weekly_delta_input,
    handle_profile_edit_callback,
)
from lib.handlers.ask import (  # noqa: E402,F401
    handle_ask,
    handle_ask_photo,
)
from lib.handlers.body import (  # noqa: E402,F401
    handle_water_quickadd,
    handle_water_callback,
    _apply_new_weight,
    _weight_change_reply,
    handle_weight_input,
)
from lib.security import is_private_chat  # noqa: E402
from lib import spend as _spend  # noqa: E402,F401  stream C: registers the openai.before_call spend cap
from lib.handlers.barcode_flow import (  # noqa: E402,F401
    _save_barcode_meal,
    handle_barcode_callback,
    _portion_keyboard_for_product,
    handle_barcode_manual_input,
    handle_barcode_grams_input,
    handle_label_name,
)
from lib.handlers.menu import (  # noqa: E402,F401
    handle_menu_photo,
    handle_menu_callback,
)
from lib.handlers.plan import (  # noqa: E402,F401
    handle_ai_menu_callback,
    handle_recipes_callback,
    _build_and_send_plan,
    _send_plan_day,
    handle_plan_pantry_input,
    handle_plan_callback,
    _run_suggest_meal,
    handle_fridge_input,
    _handle_pantry_photo,
    handle_fridge_photo,
    handle_plan_pantry_photo,
    handle_suggest_callback,
)
from lib.handlers.meal_flow import (  # noqa: E402,F401
    handle_photo,
    handle_text_entry,
    handle_voice,
    handle_meal_type_callback,
    handle_moderation_callback,
    handle_manual_text_input,
    handle_alternates_pick,
    handle_meal_manage_callback,
    handle_fav_callback,
    handle_relog_callback,
    handle_undo_callback,
)
from lib.handlers import privacy as privacy_handlers  # noqa: E402  # stream G
from lib.handlers import wellbeing as wellbeing_handlers  # noqa: E402  # stream F: registers card/summary hooks + wellbeing.ask job
from lib.handlers import diary as diary_handlers  # noqa: E402  # stream E
from lib.handlers import training as training_handlers  # noqa: E402  # training days, height for the direct tone
from lib.handlers import routine as routine_handlers  # noqa: E402  # extended onboarding, reminders
from lib.handlers import app_login as app_login_handlers  # noqa: E402  # iPhone app login (lib/app_auth.py)
from lib import app_auth as _app_auth  # noqa: E402
from lib import notify as _notify  # noqa: E402
from lib.handlers import recognition as recognition_handlers  # noqa: E402  # stream K: photo router, dish variants
from lib.handlers.commands import (  # noqa: E402,F401
    handle_command,
)
# stream D: Telegram Stars payments (lib/handlers/payments.py)
from lib import age_policy, quota_ledger  # noqa: E402
from lib.handlers import payments as _payments  # noqa: E402
# stream J: guest mode (N28), referrals (N14), share buttons (N27)
from lib.handlers import guest as _guest  # noqa: E402
from lib import referrals as _referrals, share as _share  # noqa: E402


MAX_WEBHOOK_BYTES = 512 * 1024


setup_sentry("webhook")


class handler(BaseHTTPRequestHandler):
    @http_handler("webhook")
    def do_POST(self):
        secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        # Constant-time comparison to avoid leaking secret bytes via timing.
        # `hmac.compare_digest` requires same-length bytes, hence the encode.
        if not WEBHOOK_SECRET or not hmac.compare_digest(
            secret.encode("utf-8"), WEBHOOK_SECRET.encode("utf-8")
        ):
            self.send_response(403)
            self.end_headers()
            return

        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length > MAX_WEBHOOK_BYTES:
            self.send_response(413)
            self.end_headers()
            return

        try:
            raw = self.rfile.read(length) if length else b"{}"
            update = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self._respond_ok()
            return

        message = update.get("message") if isinstance(update, dict) else None
        receipt = isinstance(message, dict) and (message.get("successful_payment") or message.get("refunded_payment"))
        if receipt:
            from lib import stage_qa
            if stage_qa.active():
                self._respond_ok()
                return
            try:
                result = _payments.persist_receipt(message)
            except Exception:
                error("billing_receipt_not_committed")
                self.send_response(503)
                self.end_headers()
                return

        # 2026-05: respond 200 to Telegram BEFORE running process_update.
        # Telegram's webhook timeout is ~60s; our process_update can run
        # 30–90s when OpenAI vision is slow on a meal photo (analyze_photo
        # + getFile + cold-start init_db). When the response is delayed,
        # Telegram resends the same update — the retry runs the SAME
        # handler again, which pops `pending_photos` (the first call
        # already popped it) and ends up emitting `errors.pending_expired`
        # ("10 minutes passed") even though only seconds elapsed.
        #
        # By flushing 200 first, Telegram considers the delivery
        # successful and never retries. The Vercel function still has
        # up to 300s to complete the work in the same invocation.
        self._respond_ok()
        try:
            self.wfile.flush()
        except Exception:
            pass  # already-closed write end isn't fatal — work continues

        try:
            if receipt:
                _payments.notify_receipt(message, result)
            else:
                process_update(update)
        except Exception as exc:
            # process_update handles its own errors; this is the last net
            # (e.g. a bug in the failure path itself).
            error("webhook_process_update_failed", exc=exc,
                  update_id=update.get("update_id") if isinstance(update, dict) else None)

    def do_GET(self):
        # The webhook only handles POST from Telegram. Don't leak deployment
        # info to unauthenticated probes.
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.end_headers()

    def _respond_ok(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True}).encode())


# ---------- Failure path / service updates ----------

# Run the service-table cleanup from the webhook on roughly one update in
# CLEANUP_EVERY_N_UPDATES (the nightly cron should run it too). The user's
# reply has already been sent by then, so the extra DELETEs cost no latency.
CLEANUP_EVERY_N_UPDATES = 500


def _update_locale(conn, update: dict) -> str:
    """Best-effort locale for the failure message: stored profile first,
    Telegram's language_code if the DB is unusable."""
    src = update.get("callback_query") or update.get("message") or {}
    user = src.get("from") or {}
    if conn is not None and user.get("id"):
        try:
            profile = get_profile(conn, user["id"])
            if profile and profile.get("lang"):
                return i18n_mod.locale_of(profile)
        except Exception:
            safe_rollback(conn)
    return i18n_mod.normalize_lang(user.get("language_code"))


def _notify_failure(conn, update: dict) -> None:
    """FIX_PLAN 1.7: we already answered 200, so Telegram won't redeliver.
    Tell the user something went wrong instead of staying silent."""
    try:
        cb = update.get("callback_query")
        message = (cb or {}).get("message") or update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if not cb and not update.get("message"):
            return  # service update (my_chat_member, …): nobody to tell
        locale = _update_locale(conn, update)
        if cb and cb.get("id"):
            answer_callback_query(cb["id"], i18n_mod.t("core_a.error_toast", locale=locale))
        if chat_id:
            send_message(chat_id, i18n_mod.t("core_a.error_generic", locale=locale))
    except Exception as exc:
        error("webhook_notify_failure_failed", exc=exc)


def _handle_my_chat_member(conn, mcm: dict) -> None:
    """FIX_PLAN 1.11: Telegram tells us directly when a user blocks
    (`kicked`) or unblocks (`member`) the bot in a private chat."""
    if (mcm.get("chat") or {}).get("type") != "private":
        return
    user_id = (mcm.get("from") or {}).get("id")
    status = (mcm.get("new_chat_member") or {}).get("status")
    if not user_id:
        return
    if status == "kicked":
        set_blocked(conn, user_id, True)
    elif status == "member":
        set_blocked(conn, user_id, False)


def _claim(conn, update: dict) -> bool:
    """FIX_PLAN 1.10: skip an update_id we've already handled. Fails open:
    if the idempotency table is unreachable, process rather than drop."""
    try:
        return claim_update(conn, update.get("update_id"))
    except Exception as exc:
        error("webhook_claim_update_failed", exc=exc, update_id=update.get("update_id"))
        return True


def _maybe_cleanup(conn, update: dict) -> None:
    update_id = update.get("update_id")
    if not isinstance(update_id, int) or update_id % CLEANUP_EVERY_N_UPDATES:
        return
    try:
        cleanup_service_tables(conn)
    except Exception as exc:
        safe_rollback(conn)
        error("webhook_cleanup_failed", exc=exc)


# ---------- Main dispatcher ----------

def process_update(update: dict) -> None:
    from lib import stage_qa
    if stage_qa.active() and not any(k in update for k in ("message", "callback_query")):
        return
    # stream D: pre_checkout_query must be answered within 10 s, so it (and
    # BotSubscriptionUpdated) is handled before init_db and the cleanups.
    try:
        if _payments.handle_early_update(update):
            return
    except Exception as exc:
        error("webhook_payment_update_failed", exc=exc, update_id=update.get("update_id"))
        return
    # stream J: @KusWise mentioned in a chat the bot is not in (guest mode).
    if "guest_message" in update:
        _guest.handle_update(update)
        return
    # Stream C (FIX_PLAN 2.16): stay silent outside private chats, so profile
    # data and meal logs never land in a group. The family circle (2.1)
    # will opt groups in explicitly.
    if not is_private_chat(update):
        return
    conn = None
    token = quota_ledger.begin("tg", update.get("update_id"))
    try:
        conn = get_conn()
        init_db(conn)
        if stage_qa.active() and not stage_qa.admit(conn, update):
            return
        if not _claim(conn, update):
            return  # redelivered update — already handled
        cleanup_stale_pending(conn, minutes=10)
        cleanup_stale_analyses(conn, minutes=10)
        cleanup_stale_chat(conn, minutes=60)

        # FIX_PLAN 1.11: an edit of an already-sent message is not a new
        # message (it used to re-run the meal analysis, add water again,
        # rebuild /plan). Ignore edits entirely.
        if "edited_message" in update:
            return

        if "my_chat_member" in update:
            _handle_my_chat_member(conn, update["my_chat_member"])
            return

        if "callback_query" in update:
            cb_user_id = update["callback_query"].get("from", {}).get("id")
            if not _is_allowed(cb_user_id):
                _reject_cb(update["callback_query"])
                return
            cb_msg = update["callback_query"].get("message") or {}
            cb_chat_id = (cb_msg.get("chat") or {}).get("id")
            ui_sync.begin(cb_user_id, cb_chat_id)
            cb_data = update["callback_query"].get("data") or ""
            if cb_chat_id == cb_user_id and cb_user_id and privacy_handlers.privacy.is_enabled(cb_user_id):
                privacy_handlers.privacy.touch_activity(conn, cb_user_id)
            if (cb_user_id and not cb_data.startswith(("prv:del:", "pay:c", "pay:rf", "pay:w", "pay:x"))
                    and age_policy.needs_age(get_profile(conn, cb_user_id), cb_user_id)):
                answer_callback_query(update["callback_query"]["id"])
                send_message(cb_chat_id, i18n_mod.t("age.prompt", locale=i18n_mod.normalize_lang(
                    update["callback_query"]["from"].get("language_code"))))
                return
            if (cb_user_id and age_policy.pilot(cb_user_id)
                    and age_policy.restricted(get_profile(conn, cb_user_id), cb_user_id)
                    and not cb_data.startswith(("prv:", "pay:c", "pay:rf", "pay:w", "pay:x", "nudge:off"))):
                answer_callback_query(update["callback_query"]["id"])
                send_message(cb_chat_id, i18n_mod.t("age.restricted", locale=i18n_mod.normalize_lang(
                    update["callback_query"]["from"].get("language_code"))))
                return
            if (cb_chat_id == cb_user_id and cb_data
                    and not cb_data.startswith(("prv:", "nudge:off", "pay:w", "pay:rf", "pay:x", "pay:t"))):
                _payments.visit_chat(conn, update["callback_query"]["from"], show_notice=cb_data != "pay:o")
            handle_callback(conn, update["callback_query"])
            return

        message = update.get("message")
        if not message:
            return

        # stream D: successful_payment / refunded_payment (+ /paysupport
        # replies) — before the allow-list and onboarding gates: money
        # Telegram took is recorded whoever sent it.
        if update.get("message") and _payments.handle_payment_message(conn, message):
            return

        user = message.get("from", {})
        user_id = user.get("id")
        # Persist the two Telegram fields as-is. `username` is the public
        # @handle (often empty); `first_name` is the display name. Do NOT
        # collapse them — the admin panel renders `@username` vs plain
        # display-name differently and depends on the distinction.
        username = user.get("username") or ""
        first_name = user.get("first_name") or ""

        # F-15 attribution: parse the deep-link payload from `/start <token>`
        # so we can attribute the signup to the surface that sent them
        # (site banner, IG bio, partner, QR, etc.). Sanitise to Telegram's
        # allowed `[A-Za-z0-9_-]{1,64}` set + truncate. Empty / typed
        # `/start` falls through to source="" (organic). First-write-wins
        # is enforced inside upsert_user so repeat-tappers stay attributed
        # to their first arrival surface.
        _msg_text = (message.get("text") or "").strip()
        source = ""
        if _msg_text.startswith("/start") and len(_msg_text) > 6:
            _raw = _msg_text[6:].strip()
            source = "".join(c for c in _raw if c.isalnum() or c in "_-")[:64]
        # iPhone app login (/start al_<challenge>): not a signup source.
        login_challenge = _app_auth.parse_start(source) if source else None
        login_purpose = "login"
        # /start ak_<challenge>: join an Apple-only app account to this chat.
        if source and login_challenge is None:
            login_challenge = _app_auth.parse_link_start(source)
            login_purpose = "link"
        if source.startswith((_app_auth.START_PREFIX, _app_auth.LINK_PREFIX)):
            source = ""

        if not _is_allowed(user_id):
            chat_id = message.get("chat", {}).get("id")
            if chat_id:
                # Profile may not exist yet — locale falls back to EN. The
                # rejection path only fires under a non-empty ALLOWED_USER_IDS
                # (dev/staging), so polishing per-user locale isn't worth it.
                send_message(chat_id, i18n_mod.t("auth.not_authorized", locale="en"))
            return

        if user_id:
            upsert_user(conn, user_id, username, first_name, source)

        chat_id = message["chat"]["id"]

        # Onboarding takes precedence over everything except explicit /start reset.
        profile = get_profile(conn, user_id) if user_id else None
        # F-16: auto-clear blocked_at on inbound message. If we'd previously
        # marked them blocked (TG 400/403 on a send) but they're messaging
        # us now, they've unblocked the bot — flip the flag so they re-enter
        # notification cohorts on the next cron fire.
        if user_id and profile and profile.get("blocked_at"):
            set_blocked(conn, user_id, False)
            profile["blocked_at"] = None
        if user_id:
            _notify.touch_active(conn, user_id)
        # FIX_PLAN 1.21: an input state left from long ago (an abandoned
        # /menu, an /ask thread from two days back) must not capture this
        # message. Clear it when older than its TTL and route normally.
        if user_id and profile and profile.get("awaiting_input_type"):
            try:
                if expire_input_state_if_stale(conn, user_id, profile["awaiting_input_type"]):
                    profile["awaiting_input_type"] = None
            except Exception as exc:
                error("expire_input_state_failed", exc=exc, user_id=user_id)
        text = (message.get("text") or "").strip()
        is_start = text.lower().startswith("/start")
        if not is_start or login_challenge:
            ui_sync.begin(user_id, message.get("chat", {}).get("id"), profile)
        if is_start and user_id and login_challenge:
            app_login_handlers.handle_login_start(conn, chat_id, user_id, profile,
                                                  user.get("language_code"), login_challenge,
                                                  purpose=login_purpose)
            return
        # stream J: invite link /start ref_<code> (N14). Records the inviter
        # for a brand-new user only; onboarding (stream E) runs as usual.
        # Before the age question: its answer comes in another message.
        if is_start and user_id and source.startswith(_referrals.PREFIX):
            _referrals.attach(conn, user_id, source, profile, via="start")

        if user_id == chat_id and user_id:
            if text.lower() == "/stopiphone" or (is_start and source in {"site_app_waitlist", "site_app_waitlist_uk"}):
                from lib.launch_alert import set_alert
                enabled = text.lower() != "/stopiphone"
                locale = i18n_mod.locale_of(profile) if profile else ("uk" if source.endswith("_uk") else "en")
                set_alert(conn, user_id, enabled)
                key = "billing_d.ios_joined" if enabled else "billing_d.ios_left"
                send_message(chat_id, i18n_mod.t(key, locale=locale))
                return
            cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
            if age_policy.needs_age(profile, user_id) and cmd not in (
                    *privacy_handlers.COMMANDS, "/paysupport", "/stop", "/cancel", "/mute"):
                # An unfinished row's 'en' is the column default, not a choice: take
                # Telegram's language, and save it with the age, or a teenager's
                # next messages would switch to English.
                lang = i18n_mod.locale_of(profile)
                if lang == "en" and (profile or {}).get("onboarding_step") != "done":
                    lang = diary_handlers._new_user_lang(profile, user.get("language_code"))
                locale = i18n_mod.locale_of({"lang": lang})
                if not text.isdecimal() or len(text) > 3 or not age_policy.valid(int(text)):
                    send_message(chat_id, i18n_mod.t("age.prompt", locale=locale))
                    return
                ensure_profile_row(conn, user_id)
                update_profile(conn, user_id, age=int(text), lang=lang)
                if int(text) < 18:
                    send_message(chat_id, i18n_mod.t("age.guidance", locale=locale))
                    if age_policy.pilot(user_id):
                        send_message(chat_id, i18n_mod.t("age.restricted", locale=locale))
                        return
                handle_start(conn, chat_id, user_id, first_name, get_profile(conn, user_id),
                             language_code=user.get("language_code"))
                return
            if age_policy.restricted(profile, user_id) and cmd not in (
                    *privacy_handlers.COMMANDS, "/paysupport", "/stop", "/cancel", "/mute"):
                locale = i18n_mod.locale_of(profile)
                if cmd in ("/today", "/meals", "/water"):
                    from lib import app_api
                    ctx = app_api.Ctx(conn, user, profile)
                    status, result = app_api.act_day(ctx, {})
                    if status == 200:
                        totals = result["totals"]
                        send_message(chat_id, i18n_mod.t("age.diary", locale=locale,
                                     count=totals["meals"], kcal=totals["kcal"],
                                     water=result["water_ml"]))
                        return
                send_message(chat_id, i18n_mod.t("age.restricted", locale=locale))
                return
            # Ignore Telegram service events, opt-outs, data and support requests.
            if (not user.get("is_bot") and any(message.get(k) for k in (
                    "text", "photo", "voice", "audio", "video", "document", "sticker", "video_note", "animation"))
                    and cmd not in (*privacy_handlers.COMMANDS, "/paysupport", "/stop", "/cancel", "/mute")):
                _payments.visit_chat(conn, user, profile, show_notice=cmd != "/premium")
            if cmd in ("/premium", "/paysupport", "/terms", "/privacy"):
                locale_profile = profile or {"lang": i18n_mod.normalize_lang(user.get("language_code"))}
                if _payments.handle_command(conn, message, cmd, locale_profile):
                    return
        # stream G: /privacy /terms /delete /export (work mid-onboarding too),
        # activity stamp for retention, health-consent checks. No-op unless
        # the privacy_cmds flag is on for this user.
        if user_id and privacy_handlers.on_message(conn, chat_id, user_id, text, profile):
            return

        if is_start:
            # /start: always (re)introduce + begin onboarding if incomplete
            handle_start(
                conn, chat_id, user_id, first_name, profile,
                language_code=user.get("language_code"),
            )
            return

        # stream E: diary_v2 — a new user's food is logged before any
        # question (value first, N1); the profile is completed with defaults.
        if user_id and not profile_is_complete(profile) and diary_handlers.adopt_new_user(
                conn, chat_id, user_id, message, profile):
            profile = get_profile(conn, user_id)

        # If onboarding not complete, route every message through onboarding handler.
        if user_id and not profile_is_complete(profile):
            # Allow /help without a profile
            if text.lower().startswith("/help"):
                send_message(chat_id, help_message(i18n_mod.locale_of(profile)))
                return
            if message.get("photo"):
                send_message(chat_id, _t("onboarding.required", profile))
                return
            handle_onboarding_text(conn, chat_id, user_id, first_name, text, profile)
            return

        # ----- Normal flow (profile complete) -----

        # FIX_PLAN 1.20: /cancel is advertised by almost every prompt, so it
        # is handled once, before any state-specific branch can swallow it
        # (the manual-correction branch used to send "/cancel" to OpenAI as
        # a meal edit; other states answered "unknown command"). It drops
        # every pending analysis / photo and clears the input state.
        if user_id and (text.lower().strip() == "/cancel" or text.lower().startswith("/cancel@")):
            pop_pending_analysis(conn, user_id)
            pop_pending_entry(conn, user_id)
            set_awaiting_input(conn, user_id, None)
            send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return

        if message.get("voice") or message.get("audio"):
            # handle_voice refuses `audio` (music files) with a hint.
            handle_voice(conn, message)
            return

        # F-9: when the user is in /menu mode, photos go to the OCR path
        # instead of the standard meal-analysis flow.
        if message.get("photo") and profile and profile.get("awaiting_input_type") == "menu_photo":
            handle_menu_photo(conn, message, profile)
            return

        # F-11 / F-10 extension: a photo of the fridge / pantry while the
        # user is in pantry-input mode → OCR the visible food and feed the
        # extracted list straight into the existing pantry handler.
        if message.get("photo") and profile and profile.get("awaiting_input_type") == "fridge_ingredients":
            handle_fridge_photo(conn, message, profile)
            return
        if message.get("photo") and profile and profile.get("awaiting_input_type") == "plan_pantry":
            handle_plan_pantry_photo(conn, message, profile)
            return

        # Photo replied to /ask prompt: vision-aware Q&A instead of meal log.
        # Caption (if any) is the question; missing caption uses default.
        if message.get("photo") and _is_reply_to_ask_prompt(message):
            handle_ask_photo(conn, message, profile)
            return

        # Photo arriving while the user is in a text-input state is an
        # implicit "abandon the prompt" signal. Clear `awaiting_input_type`
        # so the user's next plain-text message isn't trapped by the input
        # handler — same Sergey-family bug we fixed in commit 0e46a66 but
        # for the photo path. Photo-expecting states (`menu_photo`,
        # `fridge_ingredients`, `plan_pantry`) are handled by the more
        # specific branches above and never reach this point.
        if (
            message.get("photo")
            and user_id
            and profile
            and profile.get("awaiting_input_type") in _TEXT_INPUT_STATES
        ):
            set_awaiting_input(conn, user_id, None)
            # fall through to handle_photo below — the photo is a legit meal log

        if message.get("photo"):
            handle_photo(conn, message)
            return

        if not text:
            return

        # Bilingual reply-keyboard dispatch: accepts UA + EN labels for all
        # 11 buttons, plus legacy pre-F-2b UA labels. See lib.formatters.
        _menu_labels = menu_button_labels()
        _dashboard_labels = {btn_label("dashboard", locale=l) for l in ("uk", "en")}
        _water_labels     = {btn_label("water",     locale=l) for l in ("uk", "en")}
        if text in _dashboard_labels:
            send_message(
                chat_id,
                _t("dashboard.open_prompt", profile),
                reply_markup=dashboard_inline_keyboard(locale=i18n_mod.locale_of(profile), user_id=user_id),
            )
            return
        if text in _water_labels:
            # Quick-add 250 ml and reply with updated bar + keyboard.
            handle_water_quickadd(conn, chat_id, user_id, amount_ml=250)
            return
        if text in _menu_labels:
            mapped = button_text_to_command(text)
            if mapped:
                handle_command(conn, message, mapped, first_name, profile)
                return

        # Height answer for the direct tone (asked once, when it is picked).
        if user_id and training_handlers.on_text(conn, chat_id, user_id, text, profile):
            return

        # "Tell me about yourself" answers and typed reminder times.
        if user_id and routine_handlers.on_text(conn, chat_id, user_id, text, profile):
            return

        # stream E: diary_v2 — purpose questions, "✏️ fix", a reply to a
        # meal card, "there were 2 eggs" (N1, N2). No-op when the flag is off.
        if user_id and diary_handlers.on_text(conn, message, text, profile):
            return

        # F4: meal-edit / manual-correction takes priority over every
        # awaiting_input_type branch below, mirroring the order
        # `handle_voice` has used since day one. Without this, a stuck
        # 'weight' state from the weekly cron silently steers meal-edit
        # text into the weight handler ("not a number" error).
        if user_id:
            _pending_for_text = get_pending_analysis(conn, user_id)
            if _pending_for_text and _pending_for_text["awaiting_manual"]:
                handle_manual_text_input(conn, message, text, _pending_for_text, profile)
                return

        # Weight check-in / manual weight edit.
        #  - "/skip" / "skip" / a bare number → the weight handler (it
        #    does skip + range validation). We must NOT gate this on
        #    `not text.startswith("/")`, or the "/skip" the check-in
        #    prompt advertises never reaches the handler and dies in the
        #    command dispatcher as "unknown command".
        #  - any other NON-command text → implicit "abandon the prompt"
        #    signal: clear the state and fall through to normal meal
        #    logging, mirroring the photo guard (~line 525) and the
        #    voice handler (neither traps a non-weight message).
        #    Without this, the weekly cron's pushed 'weight' state
        #    turned every typed meal into a "weight.not_a_number" loop
        #    until the user sent a number or /cancel.
        #  - a real slash command (/profile, /ask, …) → fall through
        #    unchanged; weight state preserved.
        # (Scar 5.10.)
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "weight"
        ):
            _cleaned = text.strip()
            if _cleaned.lower() in ("/skip", "skip") or _parse_float(_cleaned) is not None:
                handle_weight_input(conn, chat_id, user_id, first_name, text, profile)
                return
            if not _cleaned.startswith("/"):
                set_awaiting_input(conn, user_id, None)
                profile["awaiting_input_type"] = None
                # fall through to the meal-logging path below
            # else: a real command (e.g. /profile) — fall through unchanged

        # Manual water-target entry from /profile → Water goal → Custom value.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "water_target"
            and not text.startswith("/")
        ):
            handle_water_target_input(conn, chat_id, user_id, text)
            return

        # Motivation target-weight entry from /profile → Target weight.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "target_weight"
            and not text.startswith("/")
        ):
            handle_target_weight_input(conn, chat_id, user_id, text, profile)
            return

        # F-5: weekly delta input (kg/week target).
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "weekly_delta"
            and not text.startswith("/")
        ):
            handle_weekly_delta_input(conn, chat_id, user_id, text, profile)
            return

        # F-8: custom barcode portion grams input.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "barcode_grams"
            and not text.startswith("/")
        ):
            handle_barcode_grams_input(conn, chat_id, user_id, first_name, text, profile)
            return

        # F-8: manual EAN entry (fallback when camera path fails).
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "barcode_manual"
            and not text.startswith("/")
        ):
            handle_barcode_manual_input(conn, chat_id, user_id, text, profile)
            return

        # A name for a label photo that shows only the nutrition table.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "label_name"
            and not text.startswith("/")
        ):
            handle_label_name(conn, chat_id, user_id, text, profile)
            return

        # The bot waited for a photo of a label, words came: an ordinary message.
        if user_id and profile and str(profile.get("awaiting_input_type") or "").startswith("label_photo:"):
            set_awaiting_input(conn, user_id, None)
            profile["awaiting_input_type"] = None

        # F-10: pantry items capture for /plan.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "plan_pantry"
            and not text.startswith("/")
        ):
            handle_plan_pantry_input(conn, chat_id, user_id, text, profile)
            return

        # F-11: fridge ingredients capture for /suggest_meal variation.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "fridge_ingredients"
            and not text.startswith("/")
        ):
            handle_fridge_input(conn, chat_id, user_id, text, profile)
            return

        # Active /ask thread: any plain text continues the conversation.
        # Slash commands escape (handled by the command dispatcher below).
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "ask_thread"
            and text
            and not text.startswith("/")
        ):
            handle_ask(conn, user_id, chat_id, text, profile)
            return

        # AI menu smart intent: user tapped the merged AI button (or ran /ai),
        # then typed a message instead of tapping a chooser button. Classify
        # the text and route to the right handler. Slash commands fall
        # through to the command dispatcher below.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "ai_menu"
            and text
            and not text.startswith("/")
        ):
            set_awaiting_input(conn, user_id, None)
            intent = _classify_ai_intent(text)
            if intent == "ask":
                handle_ask(conn, user_id, chat_id, text, profile)
            elif intent == "fridge":
                _run_suggest_meal(conn, chat_id, user_id, profile,
                                  pantry=text, extra_hint="")
            else:  # 'suggest'
                _run_suggest_meal(conn, chat_id, user_id, profile,
                                  pantry="", extra_hint=text)
            return

        # Free-text IANA timezone from /timezone → Other zone.
        # Slash commands escape to the command dispatcher below.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") == "timezone"
            and not text.startswith("/")
        ):
            handle_timezone_input(conn, chat_id, user_id, text)
            return

        # Free-text health profile input (allergens / conditions) from /health.
        # Slash commands escape to the command dispatcher below.
        if (
            user_id
            and profile
            and profile.get("awaiting_input_type") in ("health_allergens", "health_conditions")
            and not text.startswith("/")
        ):
            handle_health_input(conn, chat_id, user_id, text, profile["awaiting_input_type"])
            return

        # Only intercept an ordinary question, never slash commands or an
        # answer to an active form. /ask and ask_thread use handle_ask.
        if user_id and profile and not profile.get("awaiting_input_type") and not text.startswith("/"):
            from lib.handlers.ask import handle_product_help
            if handle_product_help(conn, chat_id, text, profile):
                return

        # stream F: a note after "Other" or a "how I feel" message is a
        # wellbeing mark, not a meal (no-op unless the wellbeing flag is on).
        if user_id and wellbeing_handlers.on_text(conn, chat_id, user_id, text, profile):
            return

        if text.startswith("/"):
            handle_command(conn, message, text, first_name, profile)
            return

        reply_to = message.get("reply_to_message") or {}
        # F-2b: ASK_PROMPT now has UA + EN versions; compare against both so a
        # reply matches regardless of which locale the user was on when sent.
        _ask_prompts = ask_prompts()
        replying_to_bot = bool(reply_to.get("from", {}).get("is_bot"))
        replying_to_ask_prompt = replying_to_bot and reply_to.get("text") in _ask_prompts
        # Continue an in-flight /ask thread: a reply to ANY bot message when
        # the user has chat_session rows in the rolling 60-min window means
        # they're still chatting with us, not logging a meal.
        in_active_thread = (
            replying_to_bot
            and user_id
            and count_chat_messages(conn, user_id, minutes=60) > 0
        )
        if user_id and (replying_to_ask_prompt or in_active_thread):
            handle_ask(conn, user_id, chat_id, text, profile)
            return

        # F4: the awaiting_manual route is now handled above (top of the
        # text dispatcher), mirroring `handle_voice`'s precedence. If we
        # reach here, no FSM state matched — fall through to default
        # meal-logging text entry.
        handle_text_entry(conn, message, text)
    except Exception as exc:
        # FIX_PLAN 1.7: log, reset the connection, tell the user.
        error("webhook_process_update_failed", exc=exc,
              update_id=update.get("update_id"))
        if conn is not None:
            safe_rollback(conn)
        _notify_failure(conn, update)
    finally:
        try:
            quota_ledger.finish(conn, token)
        except Exception:
            error("quota_resolution_pending")
            if conn is not None:
                safe_rollback(conn)
        if conn is not None:
            _maybe_cleanup(conn, update)
            ui_sync.finish(conn)
            try:
                conn.close()
            except Exception:
                pass


# ---------- Callback router ----------

# Callbacks that act on the current pending analysis (meal preview).
_PREVIEW_CALLBACK_PREFIXES = ("mod:", "pick:")


def _preview_is_outdated(conn, cb: dict, user_id: int) -> bool:
    """FIX_PLAN 1.10: True when the tapped preview is not the one the
    pending analysis belongs to (the user sent a newer photo / text since).
    Without this ✅ under an old preview saved the newer analysis."""
    tapped = (cb.get("message") or {}).get("message_id")
    if not tapped:
        return False
    pending = get_pending_analysis(conn, user_id)
    current = (pending or {}).get("preview_message_id")
    return bool(current) and current != tapped


def handle_callback(conn, cb: dict) -> None:
    """Route a callback; a malformed callback_data (FIX_PLAN 1.4 — a bare
    `int()` on a forged, truncated or very old button payload) answers
    "button out of date" instead of crashing the update."""
    _notify.touch_active(conn, (cb.get("from") or {}).get("id"))
    try:
        _dispatch_callback(conn, cb)
    except (ValueError, IndexError) as exc:
        safe_rollback(conn)
        # Logged as an error (Sentry): almost always a stale/forged button,
        # but a real parsing bug deeper in a handler lands here too.
        error("callback_bad_data", exc=exc, data=str(cb.get("data", ""))[:64])
        profile = None
        try:
            profile = get_profile(conn, (cb.get("from") or {}).get("id"))
        except Exception:
            safe_rollback(conn)
        locale = i18n_mod.locale_of(profile) if profile else i18n_mod.normalize_lang(
            (cb.get("from") or {}).get("language_code"))
        answer_callback_query(cb.get("id"), i18n_mod.t("core_a.button_outdated", locale=locale))


def _dispatch_callback(conn, cb: dict) -> None:
    data = cb.get("data", "")
    # stream G: privacy buttons, and the health-consent gate in front of
    # the /health input buttons (both no-op unless privacy_cmds is on).
    if data.startswith(privacy_handlers.PREFIX):
        privacy_handlers.handle_privacy_callback(conn, cb)
        return
    if data.startswith("h:set:") and privacy_handlers.health_consent_gate(conn, cb):
        return
    if data.startswith("onb:"):
        handle_onboarding_callback(conn, cb)
        return
    if data.startswith(wellbeing_handlers.PREFIXES):  # stream F: wb: / tone: (tone is picked in onboarding)
        wellbeing_handlers.handle_callback(conn, cb)
        return
    if data.startswith(training_handlers.PREFIX):  # training days (asked in onboarding too)
        training_handlers.handle_callback(conn, cb)
        return
    if data.startswith(_app_auth.CALLBACK_PREFIX):  # "end all app sign-ins" (lib/app_auth.py)
        app_login_handlers.handle_callback(conn, cb)
        return
    if data.startswith(routine_handlers.PREFIX):  # daily routine, reminder buttons (flag `routine`)
        routine_handlers.handle_callback(conn, cb)
        return
    # Billing and payment support must also work before onboarding.
    if data.startswith("pay:"):
        _payments.handle_callback(conn, cb, get_profile(conn, cb["from"]["id"]))
        return
    # Everything below requires a completed profile.
    user_id = cb["from"]["id"]
    profile = get_profile(conn, user_id)
    if not profile_is_complete(profile):
        answer_callback_query(cb["id"], _t("toast.first_start", profile))
        message = cb.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        if chat_id:
            send_message(chat_id, _t("onboarding.required", profile))
        return

    if data.startswith("energy:"):
        from lib.handlers.energy import callback
        callback(conn, cb, profile)
        return
    if data.startswith(_PREVIEW_CALLBACK_PREFIXES) and _preview_is_outdated(conn, cb, user_id):
        answer_callback_query(cb["id"], _t("core_a.preview_outdated", profile))
        return

    if data.startswith(diary_handlers.MEAL_PREFIX):  # stream E: meal card buttons
        diary_handlers.handle_meal_callback(conn, cb, profile)
    elif data.startswith(diary_handlers.DRAFT_PREFIX):  # meal drafts (lib/meal_drafts.py)
        diary_handlers.handle_draft_callback(conn, cb, profile)
    elif data.startswith("meal_type:"):
        handle_meal_type_callback(conn, cb, profile)
    elif data.startswith("mod:"):
        handle_moderation_callback(conn, cb, profile)
    elif data.startswith("pick:"):
        handle_alternates_pick(conn, cb, profile)
    elif data.startswith("barcode:"):
        handle_barcode_callback(conn, cb, profile)
    elif data.startswith("menu:"):
        handle_menu_callback(conn, cb, profile)
    elif data.startswith("plan:"):
        handle_plan_callback(conn, cb, profile)
    elif data.startswith(recognition_handlers.PREFIXES):  # stream K: img:, dish:
        recognition_handlers.handle_callback(conn, cb, profile)
    elif data.startswith("suggest:"):
        handle_suggest_callback(conn, cb, profile)
    elif data.startswith("meal_del:") or data.startswith("meal_edit:"):
        handle_meal_manage_callback(conn, cb)
    elif data.startswith("fav:"):
        handle_fav_callback(conn, cb)
    elif data.startswith("relog:"):
        handle_relog_callback(conn, cb)
    elif data.startswith("undo:"):
        handle_undo_callback(conn, cb)
    elif data.startswith("water:"):
        handle_water_callback(conn, cb)
    elif data.startswith("prof:"):
        handle_profile_edit_callback(conn, cb, profile)
    elif data.startswith("tz:"):
        handle_timezone_callback(conn, cb, profile)
    elif data.startswith("h:"):
        handle_health_callback(conn, cb, profile)
    elif data.startswith("lang:"):
        handle_language_callback(conn, cb, profile)
    elif data.startswith("nudge:"):
        handle_nudge_callback(conn, cb, profile)
    elif data.startswith("ai:"):
        handle_ai_menu_callback(conn, cb, profile)
    elif data.startswith("rec:"):
        handle_recipes_callback(conn, cb, profile)
    elif data.startswith("mem:"):  # stream H: /memory card, "remember?" buttons
        from lib.handlers.ask import handle_memory_callback
        handle_memory_callback(conn, cb, profile)
    elif data.startswith(("rep:", "ins:")):  # stream I: reports, insights
        from lib.handlers.insights import handle_callback as _insights_callback
        _insights_callback(conn, cb, profile)
    elif data.startswith("ref:"):  # stream J
        _referrals.handle_callback(conn, cb, profile)
    elif data.startswith("shr:"):  # stream J
        _share.handle_callback(conn, cb, profile)
    elif data == "noop":
        answer_callback_query(cb["id"])
    else:
        answer_callback_query(cb["id"], i18n_mod.t("toast.unknown_action", locale=i18n_mod.locale_of(profile) if profile else "en"))
