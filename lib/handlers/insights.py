"""Stream I: Telegram side of insights and reports.

* ``/report`` — choose "for a trainer" or "for a doctor", then (Premium)
  the period; get a read-only link for 7 days; list and revoke links.
* ``rep:`` buttons — the report flow:
  ``rep:k:<c|d>`` kind, ``rep:p:<c|d>:<days>`` make a link,
  ``rep:ls`` list active links, ``rep:rv:<id>`` revoke one.
* ``ins:`` buttons — ``ins:sus`` "suspicious foods" (patterns, N8/4.10),
  ``ins:so`` / ``ins:son`` seasonal tips off / on (4.9).

Everything returns False / does nothing while the ``insights`` flag is off
for the user, so ``/report`` falls back to stream E's stub.
"""
from __future__ import annotations

import html
from datetime import datetime

from lib import i18n as i18n_mod
from lib import reports, summary
from lib.log import error
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    send_message,
)

PREFIXES = ("rep:", "ins:")
_KIND_CODE = {"c": reports.KIND_COACH, "d": reports.KIND_DOCTOR}
_CODE_OF = {v: k for k, v in _KIND_CODE.items()}


def _loc(profile) -> str:
    return i18n_mod.locale_of(profile or {})


def _t(key: str, profile, **kw) -> str:
    return i18n_mod.t(f"insights_i.{key}", locale=_loc(profile), **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _today(profile):
    from lib.datehelpers import now_user
    return now_user(profile or {}).date()


def _consent(conn, user_id: int) -> bool:
    try:
        from lib.privacy import has_health_consent
        return has_health_consent(conn, user_id)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _date(value, profile) -> str:
    from lib.datehelpers import format_date_long
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value is None:
        return ""
    return format_date_long(value, _loc(profile))


# ---------- /report ----------

def report_menu(conn, user_id: int, profile) -> tuple[str, dict]:
    full = summary.full_access(conn, user_id)
    text = _t("report_menu" if full else "report_menu_free", profile, days=reports.FREE_PERIOD_DAYS)
    rows = [
        [_btn(_t("btn_report_coach", profile), "rep:k:c")],
        [_btn(_t("btn_report_doctor", profile), "rep:k:d")],
    ]
    try:
        n = reports.count_active(conn, user_id)
    except Exception:
        n = 0
        try:
            conn.rollback()
        except Exception:
            pass
    if n:
        rows.append([_btn(_t("btn_report_links", profile, n=n), "rep:ls")])
    rows.append([_btn(_t("btn_suspicious", profile), "ins:sus")])
    return text, {"inline_keyboard": rows}


def handle_report_command(conn, message: dict, profile: dict | None) -> bool:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    if not summary.enabled(user_id):
        return False
    text, kb = report_menu(conn, user_id, profile)
    send_message(chat_id, text, reply_markup=kb)
    return True


def _period_keyboard(kind: str, profile) -> dict:
    code = _CODE_OF[kind]
    row = [_btn(_t("btn_days", profile, n=d), f"rep:p:{code}:{d}") for d in reports.PERIODS]
    return {"inline_keyboard": [row[:2], row[2:]]}


def _make_link(conn, chat_id: int, user_id: int, kind: str, days: int, profile) -> None:
    full = summary.full_access(conn, user_id)
    status, token, link = reports.create_link(
        conn, user_id, kind, days, _today(profile), full=full, consent=_consent(conn, user_id))
    if status == "no_consent":
        _ask_consent(conn, chat_id, user_id, profile)
        return
    if status == "too_many":
        send_message(chat_id, _t("report_too_many", profile, n=reports.MAX_ACTIVE_LINKS),
                     reply_markup={"inline_keyboard": [[_btn(_t("btn_report_links_plain", profile), "rep:ls")]]})
        return
    if status != "ok" or not token or not link:
        send_message(chat_id, _t("report_failed", profile))
        return
    key = "report_link_doctor" if kind == reports.KIND_DOCTOR else "report_link_coach"
    text = _t(key, profile, url=html.escape(reports.report_url(token), quote=True),
              date_from=_date(link["date_from"], profile), date_to=_date(link["date_to"], profile),
              until=_date(link["expires_at"], profile), days=reports.LINK_TTL_DAYS)
    if not full:
        text += "\n\n" + _t("report_upsell", profile)
    send_message(chat_id, text, reply_markup={"inline_keyboard": [
        [_btn(_t("btn_revoke", profile), f"rep:rv:{link['id']}")],
    ]})


def _ask_consent(conn, chat_id: int, user_id: int, profile) -> None:
    send_message(chat_id, _t("report_needs_consent", profile))
    try:
        from lib import privacy
        if privacy.is_enabled(user_id):
            from lib.handlers.privacy import send_health_consent_prompt
            send_health_consent_prompt(chat_id, profile)
    except Exception as exc:
        error("report_consent_prompt_failed", exc=exc, user_id=user_id)


def _links_screen(conn, user_id: int, profile) -> tuple[str, dict]:
    links = reports.list_links(conn, user_id)
    if not links:
        return _t("report_links_empty", profile), {"inline_keyboard": []}
    lines = [_t("report_links_title", profile)]
    rows = []
    for i, ln in enumerate(links, 1):
        kind = _t("kind_doctor" if ln["kind"] == reports.KIND_DOCTOR else "kind_coach", profile)
        lines.append(_t("report_links_item", profile, n=i, kind=kind,
                        date_from=_date(ln["date_from"], profile), date_to=_date(ln["date_to"], profile),
                        until=_date(ln["expires_at"], profile), views=ln.get("views") or 0))
        rows.append([_btn(_t("btn_revoke_n", profile, n=i), f"rep:rv:{ln['id']}")])
    return "\n".join(lines), {"inline_keyboard": rows}


# ---------- weekly review buttons ----------

def weekly_keyboard(conn, user_id: int, profile) -> dict | None:
    """Under the weekly review: "suspicious foods" for users who can see
    patterns (Premium, health consent)."""
    try:
        if summary.full_access(conn, user_id) and _consent(conn, user_id):
            return {"inline_keyboard": [[_btn(_t("btn_suspicious", profile), "ins:sus")]]}
    except Exception:
        pass
    return None


# ---------- callbacks ----------

def handle_callback(conn, cb: dict, profile: dict | None) -> None:
    cb_id = cb["id"]
    data = cb.get("data", "")
    user_id = cb["from"]["id"]
    message = cb.get("message", {}) or {}
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")
    if not chat_id or not summary.enabled(user_id):
        answer_callback_query(cb_id)
        return
    parts = data.split(":")
    head, action = parts[0], (parts[1] if len(parts) > 1 else "")
    try:
        if head == "rep":
            _report_callback(conn, cb_id, chat_id, message_id, user_id, action, parts[2:], profile)
        else:
            _insights_callback(conn, cb_id, chat_id, message_id, user_id, action, profile)
    except Exception as exc:
        error("insights_callback_failed", exc=exc, user_id=user_id, data=data)
        try:
            conn.rollback()
        except Exception:
            pass
        answer_callback_query(cb_id)


def _report_callback(conn, cb_id, chat_id, message_id, user_id, action, args, profile) -> None:
    if action == "k" and args and args[0] in _KIND_CODE:
        kind = _KIND_CODE[args[0]]
        answer_callback_query(cb_id)
        if kind == reports.KIND_DOCTOR and not _consent(conn, user_id):
            _ask_consent(conn, chat_id, user_id, profile)
            return
        if summary.full_access(conn, user_id):
            key = "report_pick_period_doctor" if kind == reports.KIND_DOCTOR else "report_pick_period"
            send_message(chat_id, _t(key, profile), reply_markup=_period_keyboard(kind, profile))
        else:
            _make_link(conn, chat_id, user_id, kind, reports.FREE_PERIOD_DAYS, profile)
        return
    if action == "p" and len(args) == 2 and args[0] in _KIND_CODE and args[1].isdigit():
        answer_callback_query(cb_id)
        if message_id:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
        _make_link(conn, chat_id, user_id, _KIND_CODE[args[0]], int(args[1]), profile)
        return
    if action == "ls":
        answer_callback_query(cb_id)
        text, kb = _links_screen(conn, user_id, profile)
        send_message(chat_id, text, reply_markup=kb)
        return
    if action == "rv" and args and args[0].isdigit():
        ok = reports.revoke_link(conn, user_id, int(args[0]))
        answer_callback_query(cb_id, _t("report_revoked" if ok else "report_revoke_gone", profile))
        if message_id:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
        if ok:
            send_message(chat_id, _t("report_revoked_msg", profile))
        return
    answer_callback_query(cb_id)


def _insights_callback(conn, cb_id, chat_id, message_id, user_id, action, profile) -> None:
    locale = _loc(profile)
    if action == "sus":
        answer_callback_query(cb_id)
        if not summary.full_access(conn, user_id):
            send_message(chat_id, _t("suspicious_premium", profile), reply_markup={"inline_keyboard": [
                [_btn(_t("btn_premium", profile), "pay:o")]]})
            return
        from lib import patterns
        analysis = patterns.find_patterns(conn, user_id, profile, _today(profile))
        send_message(chat_id, patterns.suspicious_text(analysis, locale))
        if analysis.status == patterns.STATUS_NO_CONSENT:
            _ask_consent(conn, chat_id, user_id, profile)
        return
    if action in ("so", "son"):
        from lib import seasonal
        off = action == "so"
        seasonal.set_off(conn, user_id, off)
        answer_callback_query(cb_id, _t("seasonal_off_toast" if off else "seasonal_on_toast", profile))
        if message_id:
            edit_message_reply_markup(chat_id, message_id, seasonal.keyboard(locale, off=off))
        return
    answer_callback_query(cb_id)
