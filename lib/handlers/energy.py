"""The same recommendation and opt-in decision as the native app."""
from lib import energy, energy_review, i18n, targets
from lib.database import get_profile, update_profile
from lib.telegram_helpers import _dashboard_url, answer_callback_query, send_message


def show(conn, uid, profile):
    locale = i18n.locale_of(profile)

    def t(key, **kw):
        return i18n.t("energy." + key, locale=locale, **kw)

    state = energy_review.review(conn, profile)
    status = state["status"]
    lines = [t("title")]
    rows = []
    if status not in ("hidden", "missing", "manual"):
        lines.append(t("base", base=energy.reference(profile), bonus=targets.bonus(profile)["kcal"]))
    lines.append(t(status, **state))
    if status == "offer":
        rows.append([{"text": t(key, **state), "callback_data": f"energy:{key}:{state['token']}"}
                     for key in ("apply", "keep")])
    if status == "manual" and energy.estimate(profile):
        rows.append([{"text": t("auto"), "callback_data": "energy:auto"}])
    if status not in ("hidden", "manual"):
        if status != "activity":
            lines.append(t("pick"))
        for key in energy.ACTIVITY:
            selected = profile.get("energy_activity") == key
            rows.append([{"text": ("✓ " if selected else "") + t(key), "callback_data": f"energy:set:{key}"}])
        url = _dashboard_url(locale=locale, user_id=uid)
        rows.append([{"text": t("body"), "web_app": {"url": url + ("&" if "?" in url else "?") + "tab=body"}}])
    send_message(uid, "\n\n".join(lines), reply_markup={"inline_keyboard": rows} if rows else None)


def callback(conn, cb, profile):
    uid = cb["from"]["id"]
    data = cb["data"].split(":")
    answer_callback_query(cb["id"])
    if (cb.get("message", {}).get("chat") or {}).get("id") != uid:
        return
    if data[1:] == ["auto"]:
        if energy.estimate(profile):
            update_profile(conn, uid, energy_manual=False, manual_macros=None)
            profile = get_profile(conn, uid)
    elif len(data) == 3:
        action, value = data[1:]
        if action == "set" and value in energy.ACTIVITY:
            update_profile(conn, uid, energy_activity=value)
        elif not energy_review.decide(conn, uid, value, action):
            send_message(uid, i18n.t("energy.expired", locale=i18n.locale_of(profile)))
            return
        profile = get_profile(conn, uid)
    show(conn, uid, profile)
