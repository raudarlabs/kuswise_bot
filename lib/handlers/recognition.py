"""Stream K handlers: routed photos and dish variants (N15, N16, N18).

* ``handle_delivery_photo`` — a delivery / receipt screenshot → order items
  → preview → ``img:dlv:ok`` saves every item as a meal tagged "delivery".
* ``offer_pantry_choice`` — groceries / fridge photo → buttons: what to cook
  (``img:pan:cook``), 3-day plan (``img:pan:plan``), it's my meal
  (``img:food``).
* ``handle_callback`` — ``img:*`` and ``dish:*`` buttons (wired in
  ``api/webhook.py``).

Importing this module registers the ``photo.route`` (``lib.image_router``)
and ``meal_card.extra_rows`` (``lib.dishes``) providers.
"""
from __future__ import annotations

import html as _html
import json
from datetime import datetime, timedelta, timezone

from lib import dishes as dishes_mod
from lib import i18n as i18n_mod
from lib import image_router
from lib.config import language_for_locale
from lib.database import (
    get_meal_by_id,
    get_today_log,
    save_meal,
    update_streak_for_meal,
    upsert_daily_log_from_meal,
)
from lib.datehelpers import today_str_user
from lib.handlers.common import (
    _enforce_quota,
    _meal_type_by_local_hour,
    _t,
)
from lib.log import error
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    get_file_bytes,
    main_menu_keyboard,
    send_chat_action,
    send_message,
)

PREFIXES = ("img:", "dish:")
PENDING_TTL_S = 30 * 60

_SERVICE_LABELS = {"glovo": "Glovo", "bolt": "Bolt Food", "wolt": "Wolt", "uber": "Uber Eats"}

# Keys of a Telegram message kept when a photo waits for a button tap.
_KEEP_MESSAGE_KEYS = ("message_id", "chat", "from", "photo", "caption", "date")


# ---------- pending store (image_route_pending, migration 281) ----------

def save_pending(conn, user_id: int, kind: str, payload: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO image_route_pending (user_id, kind, payload, created_at)
               VALUES (%s, %s, %s, NOW())
               ON CONFLICT (user_id) DO UPDATE
               SET kind = EXCLUDED.kind, payload = EXCLUDED.payload, created_at = NOW()""",
            (user_id, kind, json.dumps(payload, ensure_ascii=False)),
        )
    conn.commit()


def pop_pending(conn, user_id: int, kinds: tuple[str, ...]) -> dict | None:
    """Claim the pending row (one DELETE … RETURNING, so a double tap gets it
    once). None when absent, of another kind, or older than the TTL."""
    with conn.cursor() as cur:
        cur.execute(
            """DELETE FROM image_route_pending WHERE user_id = %s AND kind = ANY(%s)
               RETURNING kind, payload, created_at""",
            (user_id, list(kinds)),
        )
        row = cur.fetchone()
    conn.commit()
    if not row:
        return None
    created = row[2]
    if isinstance(created, datetime):
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created > timedelta(seconds=PENDING_TTL_S):
            return None
    try:
        payload = json.loads(row[1] or "{}")
    except (TypeError, ValueError):
        return None
    payload["_kind"] = row[0]
    return payload


def _slim_message(message: dict) -> dict:
    return {k: message[k] for k in _KEEP_MESSAGE_KEYS if k in message}


def _locale(profile: dict | None) -> str:
    return i18n_mod.locale_of(profile or {})


def _largest(message: dict) -> dict:
    photos = message.get("photo") or []
    return photos[-1] if photos else {}


def _too_large(photo: dict) -> bool:
    from lib.quotas import photo_too_large
    return photo_too_large(photo, require_size=True)


# ---------- "analyse as food" fallback ----------

def food_fallback_button(profile: dict | None) -> dict:
    return {"text": _t("recognition_k.btn_its_food", profile), "callback_data": "img:food"}


def remember_photo(conn, message: dict) -> None:
    """Keep the photo so "it's my meal" can send it to the meal analysis."""
    user_id = message["from"]["id"]
    save_pending(conn, user_id, "photo", {"message": _slim_message(message)})


def _send_to_meal_flow(conn, message: dict) -> None:
    from lib.handlers.meal_flow import handle_photo
    message = dict(message)
    message[image_router.SKIP_KEY] = True
    handle_photo(conn, message)


# ---------- pantry ----------

def offer_pantry_choice(conn, message: dict, profile: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    save_pending(conn, user_id, "pantry", {"message": _slim_message(message)})
    kb = {"inline_keyboard": [
        [{"text": _t("recognition_k.btn_pantry_cook", profile), "callback_data": "img:pan:cook"}],
        [{"text": _t("recognition_k.btn_pantry_plan", profile), "callback_data": "img:pan:plan"}],
        [food_fallback_button(profile)],
        [{"text": _t("inline_button.cancel", profile), "callback_data": "img:cancel"}],
    ]}
    send_message(chat_id, _t("recognition_k.pantry_choice", profile), reply_markup=kb)


# ---------- delivery (N18) ----------

def _service_suffix(service: str | None, profile: dict | None) -> str:
    if service in _SERVICE_LABELS:
        return f" {_SERVICE_LABELS[service]}"
    if service == "receipt":
        return f" ({_t('recognition_k.receipt_label', profile)})"
    return ""


def _totals(items: list[dict]) -> dict:
    return {k: sum(float(i.get(k) or 0) for i in items)
            for k in ("calories", "protein_g", "carbs_g", "fat_g")}


def format_delivery_preview(order: dict, meal_type: str, profile: dict | None) -> str:
    lines = [_t("recognition_k.delivery_header", profile,
                service=_html.escape(_service_suffix(order.get("service"), profile), quote=False))]
    for it in order["items"]:
        qty = f" ×{it['qty']}" if int(it.get("qty") or 1) > 1 else ""
        lines.append(_t("recognition_k.delivery_item", profile,
                        name=_html.escape(it["name"], quote=False), qty=qty,
                        kcal=int(round(it["calories"]))))
    tot = _totals(order["items"])
    lines.append("")
    lines.append(_t("recognition_k.delivery_total", profile, kcal=int(round(tot["calories"])),
                    p=int(round(tot["protein_g"])), f=int(round(tot["fat_g"])),
                    c=int(round(tot["carbs_g"]))))
    lines.append(_t("recognition_k.delivery_note", profile,
                    meal_type=_t(f"meal_type.{meal_type}", profile)))
    return "\n".join(lines)


def handle_delivery_photo(conn, message: dict, profile: dict, image_bytes: bytes | None = None) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    largest = _largest(message)
    if not largest.get("file_id"):
        return
    if _too_large(largest):
        send_message(chat_id, _t("errors.photo_too_large", profile))
        return
    # N18: delivery screenshots count against the normal photo limit.
    if not _enforce_quota(conn, chat_id, user_id, "meal_photo"):
        return
    send_chat_action(chat_id, "typing")
    send_message(chat_id, _t("recognition_k.delivery_reading", profile))
    try:
        data = image_bytes or get_file_bytes(largest["file_id"])
        order = image_router.read_delivery(data, language=language_for_locale(_locale(profile)))
    except Exception as exc:
        error("delivery_read_failed", exc=exc, user_id=user_id)
        send_message(chat_id, _t("errors.photo_analysis_failed", profile))
        return
    if not order["items"]:
        remember_photo(conn, message)
        send_message(chat_id, _t("recognition_k.delivery_none", profile),
                     reply_markup={"inline_keyboard": [[food_fallback_button(profile)]]})
        return
    meal_type = _meal_type_by_local_hour(profile)
    save_pending(conn, user_id, "delivery", {**order, "meal_type": meal_type})
    from lib import quota_ledger
    quota_ledger.settle(conn, "success")
    kb = {"inline_keyboard": [[
        {"text": _t("recognition_k.btn_delivery_save", profile), "callback_data": "img:dlv:ok"},
        {"text": _t("inline_button.cancel", profile), "callback_data": "img:dlv:no"},
    ]]}
    send_message(chat_id, format_delivery_preview(order, meal_type, profile), reply_markup=kb)


def delivery_item_analysis(item: dict, service: str | None, profile: dict | None) -> dict:
    """One order line in the ``save_meal`` analysis shape, tagged "delivery"."""
    qty = f" ×{item['qty']}" if int(item.get("qty") or 1) > 1 else ""
    tag = _t("recognition_k.delivery_tag", profile)
    grams = int(item.get("grams") or 0)
    return {
        "dish_name": item["name"],
        "description": f"{item['name']}{qty} · {tag}",
        "estimated_portion": f"{grams} g" if grams else "",
        "portion_reasoning": "restaurant portion, approximate",
        "ingredients": [],
        "allergen_flags": [],
        "crohn_flags": [],
        "nutrition": {
            "calories": float(item["calories"]),
            "protein_g": float(item.get("protein_g") or 0),
            "carbs_g": float(item.get("carbs_g") or 0),
            "fat_g": float(item.get("fat_g") or 0),
            "fiber_g": 0.0,
            "sugar_g": 0.0,
        },
        "glycemic_index": {"level": "", "note": ""},
        "overall_assessment": "",
        "_source": {"kind": "delivery", "service": service or "other"},
    }


def save_delivery(conn, user_id: int, profile: dict, pending: dict) -> tuple[int, float]:
    """Save every order item; returns (count, kcal)."""
    meal_type = pending.get("meal_type") or _meal_type_by_local_hour(profile)
    service = pending.get("service")
    count, kcal = 0, 0.0
    for item in pending.get("items") or []:
        analysis = delivery_item_analysis(item, service, profile)
        save_meal(conn, user_id, meal_type, analysis, photo_file_id="",
                  raw_response=json.dumps({"_source": analysis["_source"], "item": item},
                                          ensure_ascii=False))
        upsert_daily_log_from_meal(conn, user_id, analysis)
        count += 1
        kcal += analysis["nutrition"]["calories"]
    if count:
        try:
            update_streak_for_meal(conn, user_id, today_str_user(profile))
        except Exception as exc:
            error("streak_update_failed", exc=exc, user_id=user_id)
    return count, kcal


# ---------- dish variants (N16) ----------

def _replace_dish_rows(markup: dict | None, new_rows: list[list[dict]]) -> dict | None:
    """The card's keyboard with K's ``dish:`` rows swapped for ``new_rows``
    (other streams' rows untouched, in place)."""
    rows = (markup or {}).get("inline_keyboard") or []
    out, inserted = [], False
    for row in rows:
        if any(str(b.get("callback_data", "")).startswith("dish:") for b in row):
            if not inserted:
                out.extend(new_rows)
                inserted = True
            continue
        out.append(row)
    return {"inline_keyboard": out} if inserted else None


def handle_dish_callback(conn, cb: dict, profile: dict) -> None:
    """``dish:s:<meal_id>:<grams>:<dish_id>:<variant index>``."""
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id", user_id)
    parts = cb.get("data", "").split(":")
    if len(parts) != 6 or parts[1] != "s":
        answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return
    meal_id, grams, dish_id, v_idx = int(parts[2]), int(parts[3]), parts[4], int(parts[5])
    dish = dishes_mod.dish_by_id(dish_id)
    variants = (dish or {}).get("variants") or []
    meal = get_meal_by_id(conn, meal_id, user_id)
    if not dish or not (0 <= v_idx < len(variants)) or not meal:
        answer_callback_query(cb_id, _t("core_a.button_outdated", profile))
        return
    grams = max(dishes_mod.MIN_PORTION_G, min(grams, dishes_mod.MAX_PORTION_G))
    variant = variants[v_idx]
    locale = _locale(profile)
    n = dishes_mod.apply_variant_to_meal(conn, user_id, meal, dish, variant, grams, locale=locale)
    dishes_mod.set_choice(conn, user_id, dish["id"], variant["id"])
    lang = "uk" if locale == "uk" else "en"
    answer_callback_query(cb_id, _t("recognition_k.dish_toast", profile,
                                    variant=variant["name"].get(lang) or variant["name"]["uk"]))
    card = {"id": meal_id, "user_id": user_id,
            "_dish": {"id": dish["id"], "variant": variant["id"], "grams": grams,
                      "remembered": variant["id"]}}
    new_rows = dishes_mod.variant_rows(card, profile) or []
    markup = _replace_dish_rows(message.get("reply_markup"), new_rows)
    if markup and message.get("message_id"):
        edit_message_reply_markup(chat_id, message["message_id"], markup)
    send_message(chat_id, _t(
        "recognition_k.dish_variant_saved", profile,
        dish=_html.escape(dishes_mod.display_name(dish, variant, locale), quote=False),
        grams=grams, kcal=int(round(n["calories"])), p=int(round(n["protein_g"])),
        f=int(round(n["fat_g"])), c=int(round(n["carbs_g"])),
    ))


# ---------- callbacks ----------

def handle_callback(conn, cb: dict, profile: dict) -> None:
    data = cb.get("data", "")
    if data.startswith("dish:"):
        handle_dish_callback(conn, cb, profile)
        return
    handle_img_callback(conn, cb, profile)


def handle_img_callback(conn, cb: dict, profile: dict) -> None:
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id", user_id)
    data = cb.get("data", "")

    if data in ("img:cancel", "img:dlv:no"):
        pop_pending(conn, user_id, ("pantry", "photo", "delivery"))
        answer_callback_query(cb_id, _t("toast.cancelled", profile))
        send_message(chat_id, _t("meals_mgmt.cancelled", profile),
                     reply_markup=main_menu_keyboard(locale=_locale(profile)))
        return

    if data == "img:dlv:ok":
        pending = pop_pending(conn, user_id, ("delivery",))
        if not pending:
            answer_callback_query(cb_id, _t("recognition_k.pending_expired", profile))
            return
        answer_callback_query(cb_id)
        count, kcal = save_delivery(conn, user_id, profile, pending)
        today = get_today_log(conn, user_id) or {}
        from lib import targets as targets_mod
        target = targets_mod.today_calories(conn, user_id, profile)
        send_message(chat_id, _t(
            "recognition_k.delivery_saved", profile, n=count, kcal=int(round(kcal)),
            total=int(round(float(today.get("calories") or 0))), target=int(target),
        ), reply_markup=main_menu_keyboard(locale=_locale(profile)))
        return

    if data in ("img:pan:cook", "img:pan:plan", "img:food"):
        kinds = ("pantry",) if data != "img:food" else ("pantry", "photo")
        pending = pop_pending(conn, user_id, kinds)
        photo_msg = (pending or {}).get("message")
        if not photo_msg or not photo_msg.get("photo"):
            answer_callback_query(cb_id, _t("recognition_k.pending_expired", profile))
            return
        answer_callback_query(cb_id)
        photo_msg.setdefault("from", {"id": user_id, "first_name": first_name})
        photo_msg.setdefault("chat", {"id": chat_id})
        if data == "img:food":
            from lib.handlers.barcode_flow import forget_label
            forget_label(conn, user_id, profile)
            if (profile or {}).get("awaiting_input_type") in ("barcode_grams", "barcode_manual", "label_name"):
                from lib.database import set_awaiting_input
                set_awaiting_input(conn, user_id, None)
                profile["awaiting_input_type"] = None
            _send_to_meal_flow(conn, photo_msg)
        elif data == "img:pan:cook":
            from lib.handlers.plan import handle_fridge_photo
            handle_fridge_photo(conn, photo_msg, profile)
        else:
            from lib.handlers.plan import handle_plan_pantry_photo
            handle_plan_pantry_photo(conn, photo_msg, profile)
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


__all__ = [
    "PREFIXES", "handle_callback", "handle_delivery_photo", "offer_pantry_choice",
    "remember_photo", "food_fallback_button", "save_delivery",
]
