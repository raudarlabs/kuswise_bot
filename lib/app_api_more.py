"""More actions of POST /api/app: barcode, restaurant menu, report links,
food <-> wellbeing patterns and the invite link.

Each action mirrors a chat feature and calls the chat's own functions:

* ``barcode_lookup`` / ``barcode_log``: ``lib/off.py`` (Open Food Facts),
  the ``barcode`` quota of ``api/barcode.py`` and the save path of
  ``lib/handlers/barcode_flow.py``;
* ``menu_read`` / ``menu_log``: ``lib.openai_vision.analyze_menu`` with the
  ``menu_ocr`` quota and the dish -> analysis mapping of
  ``lib/handlers/menu.py``;
* ``report_list`` / ``report_create`` / ``report_revoke``: ``lib/reports.py``
  as ``/report`` uses it (``lib/handlers/insights.py``);
* ``patterns``: ``lib/patterns.py``, the chat's "suspicious foods" screen;
* ``referral_get``: ``lib/referrals.py``, the chat's invite screen.

Helpers come from ``lib.app_api`` inside each function, so the two modules
can import each other without a cycle. ``ACTIONS`` is merged into
``lib.app_api.ACTIONS``. Nothing here sends a Telegram message.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

Result = tuple[int, dict]

EAN_RE = re.compile(r"^\d{8,14}$")
DISH_NAME_MAX = 120
MENU_ALLERGENS_MAX = 10


# ---------------------------------------------------------------- helpers --

def _number(v: Any) -> float | None:
    """A JSON number (not a bool, not a string), else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _plain_num(v: Any) -> float | int:
    """140.0 -> 140, 8.5 -> 8.5 (as the app's mock shows them)."""
    try:
        f = round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0
    return int(f) if f.is_integer() else f


def _ean(body: dict) -> str | None:
    """The code from the body: 8-14 digits. A GTIN-14 with a leading zero
    is the EAN-13 inside it (Open Food Facts knows codes of 8-13 digits)."""
    raw = body.get("ean")
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return None
    ean = str(raw).strip()
    if not EAN_RE.match(ean):
        return None
    if len(ean) == 14 and ean.startswith("0"):
        ean = ean[1:]
    return ean


def _today_date(ctx):
    return datetime.strptime(ctx.today(), "%Y-%m-%d").date()


def _iso_day(v: Any) -> str:
    if hasattr(v, "isoformat"):
        return v.isoformat()[:10]
    return str(v or "")[:10]


def _iso_utc(v: Any) -> str:
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return v
    if not isinstance(v, datetime):
        return ""
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _saved_meal(ctx, analysis: dict) -> dict:
    """Save a ready analysis like the chat's barcode and menu paths: meal
    type from the local clock, daily log, eaten_at, streak, usual portions
    (``save_analysed``). Returns the FullMeal the review screen shows.

    The analysis itself is kept as the meal's raw JSON (the chat keeps the
    Open Food Facts product or nothing), so the card, ``meal_get`` and later
    edits see its dish name and portion."""
    from lib import diary
    from lib.app_api import _meal_full
    from lib.handlers import diary as dh
    from lib.handlers.common import _meal_type_by_local_hour
    raw = json.dumps(analysis, ensure_ascii=False)
    saved = dh.save_analysed(ctx.conn, ctx.user_id, ctx.profile, analysis, raw, note="",
                             meal_type=_meal_type_by_local_hour(ctx.profile))
    ctx.conn.commit()
    from lib import wellbeing
    wellbeing.plan_after_app_save(ctx.conn, ctx.user_id, int(saved["meal_id"]))
    meal = diary.get_meal(ctx.conn, saved["meal_id"], ctx.user_id) or {"id": saved["meal_id"]}
    return _meal_full(ctx, meal)


# ---------------------------------------------------------------- barcode --

def _product_json(product: dict) -> dict:
    per = product.get("per_100g") or {}
    serving = product.get("serving_size_g")
    return {
        "ean": str(product.get("ean") or ""),
        "name": str(product.get("name") or ""),
        "brand": str(product.get("brand") or "") or None,
        "kcal_100g": _plain_num(per.get("calories")),
        "protein_100g": _plain_num(per.get("protein_g")),
        "carbs_100g": _plain_num(per.get("carbs_g")),
        "fat_100g": _plain_num(per.get("fat_g")),
        "serving_g": _plain_num(serving) if serving else None,
        "unit": product.get("unit", "g"),
        "source": product.get("source", "off"),
        "pack_g": _plain_num(product["pack_g"]) if product.get("pack_g") else None,
        "drink": bool(product.get("drink")),
        **product.get("label_data", {}),
    }


def _last_grams(ctx, ean: str) -> int | None:
    """How much of this product the person logged last time. A portion corrected afterwards
    counts as corrected: energy and macros changed alike. Sugar added on top or other
    numbers typed over it are not a portion."""
    try:
        with ctx.conn.cursor() as cur:
            cur.execute("""SELECT ai_raw_response,calories,protein_g,fat_g,carbs_g FROM meals WHERE user_id=%s
                        AND ai_raw_response LIKE %s ORDER BY id DESC LIMIT 1""",
                        (ctx.user_id, f'%"ean": "{ean}"%'))
            row = cur.fetchone()
        if not row:
            return None
        meal = json.loads(row[0])
        source = meal.get("_source") or {}
        grams, was, now = _number(source.get("grams")), source.get("eaten"), [float(x or 0) for x in row[1:]]
        for part in meal.get("ingredients") or []:
            top = part.get("added") if isinstance(part, dict) else None
            for n, key in enumerate(("calories", "protein_g", "fat_g", "carbs_g") if isinstance(top, dict) else ()):
                now[n] -= float(top.get(key) or 0)
    except Exception:
        ctx.conn.rollback()
        return None
    if not grams:
        return None
    if was and not was[0]:      # water, a zero drink: only the portion itself tells
        from lib.food_library import amount_of
        grams = amount_of(meal) or grams
    elif was and now[0] > 0:
        ratio = now[0] / was[0]
        if all(abs(n - w * ratio) <= .6 + .03 * n for n, w in zip(now[1:], was[1:])):
            grams *= ratio
    return round(grams) if 1 <= round(grams) <= 2000 else None


def _lookup(ctx, ean: str) -> tuple[dict | None, Result | None]:
    """One ``barcode`` quota unit, then Open Food Facts (as api/barcode.py)."""
    from lib import off as off_mod
    from lib.app_api import _failed, _say, _spend, err
    from lib.product_labels import valid_ean
    if not off_mod.looks_like_ean(ean) and not valid_ean(ean):
        return None, err(404, "not_found", _say(ctx, "barcode.not_found_404"))
    refused = _spend(ctx, "barcode")
    if refused:
        return None, refused
    try:
        from lib.open_food import gap
        from lib.product_labels import find, localized
        product = find(ctx, ean)
    except off_mod.LookupUnavailable:
        return None, _failed(ctx, "barcode.lookup_failed")
    except off_mod.IncompleteProduct:
        gap(ctx, ean, "incomplete")
        status, body = err(404, "not_found", _say(ctx, "barcode.incomplete"))
        return None, (status, {**body, "reason": "incomplete"})
    except Exception as exc:
        from lib.log import error
        error("off_lookup_failed", exc=exc, ean=ean, user_id=ctx.user_id)
        return None, _failed(ctx, "barcode.lookup_failed")
    if product is None:
        gap(ctx, ean, "absent")
        return None, err(404, "not_found", _say(ctx, "barcode.not_found_404"))
    return localized(product, ctx.lang), None


def act_barcode_lookup(ctx, body: dict) -> Result:
    """``{ean}`` -> ``{product: BarcodeProduct}`` (per 100 g), 404 not_found."""
    from lib.app_api import err
    ean = _ean(body)
    if ean is None:
        return err(400, "bad_request")
    product, refused = _lookup(ctx, ean)
    if refused:
        return refused
    return 200, {"product": {**_product_json(product), "last_g": _last_grams(ctx, ean)}}


def act_barcode_log(ctx, body: dict) -> Result:
    """``{ean, grams}`` -> the saved meal (FullMeal). The product is read
    again from Open Food Facts (the app keeps no server-side state between
    the two calls), so this also counts one ``barcode`` unit."""
    from lib import product_labels
    from lib.app_api import _say, err
    from lib.handlers.barcode_flow import BARCODE_GRAMS_MAX
    ean = _ean(body)
    grams = _number(body.get("grams"))
    if ean is None or grams is None or not 1 <= grams <= BARCODE_GRAMS_MAX:
        return err(400, "bad_request")
    product, refused = _lookup(ctx, ean)
    if refused:
        return refused
    expected = body.get("expected")
    if isinstance(expected, dict):
        expected = {k: v for k, v in expected.items() if k != "last_g"}
    if "expected" in body and expected != _product_json(product):
        return 409, {"error": "bad_request", "reason": "product_changed", "product": _product_json(product)}
    analysis = product_labels.meal(product, grams, ctx.lang)
    if analysis is None:
        return err(400, "bad_request", _say(ctx, "meal_edit.too_much"))
    return 200, _saved_meal(ctx, analysis)


# ------------------------------------------------------------------- menu --

def _dish_json(dish: dict) -> dict:
    from lib.handlers.menu import _dish_allergen_flags
    from lib.app_api import _int
    out = {
        "name": str(dish.get("name") or ""),
        "kcal": _int(dish.get("calories")),
        "protein": _int(dish.get("protein_g")),
        "carbs": _int(dish.get("carbs_g")),
        "fat": _int(dish.get("fat_g")),
        "note": str(dish.get("portion_note") or ""),
        "allergens": sorted({str(f["allergen"]) for f in _dish_allergen_flags(dish)}),
    }
    conf = _number(dish.get("confidence"))
    if conf is not None:
        out["confidence"] = round(max(0.0, min(1.0, conf)), 2)
    return out


def act_menu_read(ctx, body: dict) -> Result:
    """``{photo}`` (base64 JPEG / PNG / WebP) -> ``{dishes: [...]}``."""
    from lib.app_api import PHOTO_MAX_BYTES, _decode, _failed, _is_image, _spend, err
    image = _decode(body.get("photo"), PHOTO_MAX_BYTES)
    if image is None or not _is_image(image):
        return err(400, "bad_request")
    refused = _spend(ctx, "menu_ocr")
    if refused:
        return refused
    from lib.config import language_for_locale
    from lib.health import prompt_allergens
    from lib.openai_vision import analyze_menu
    try:
        dishes, _raw = analyze_menu([image], language=language_for_locale(ctx.lang),
                                    allergens=prompt_allergens(ctx.conn, ctx.user_id))
    except Exception as exc:
        from lib.log import error
        error("menu_analyze_failed", exc=exc, user_id=ctx.user_id)
        return _failed(ctx, "menu.ocr_failed")
    return 200, {"dishes": [_dish_json(d) for d in dishes or [] if isinstance(d, dict)]}


def _menu_analysis(ctx, dish: dict) -> dict | None:
    """The analysis ``lib/handlers/menu.py`` builds for a chosen dish, from
    the dish the app sends back; None when it does not hold up."""
    from lib.health import ALLERGENS, prompt_allergens
    from lib.i18n import t
    from lib.security import validate_analysis
    name = dish.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > DISH_NAME_MAX:
        return None
    nums = {}
    for key in ("kcal", "protein", "carbs", "fat"):
        v = dish.get(key, 0)
        v = 0 if v is None else _number(v)
        if v is None:
            return None
        nums[key] = v
    note = dish.get("note")
    note = note.strip()[:60] if isinstance(note, str) else ""
    allergens = dish.get("allergens") or []
    if not isinstance(allergens, list) or len(allergens) > MENU_ALLERGENS_MAX:
        return None
    own = prompt_allergens(ctx.conn, ctx.user_id) if any(isinstance(a, str) and a not in ALLERGENS for a in allergens) else []
    flags = [{"allergen": a, "confidence": "medium"}
             for a in dict.fromkeys(allergens) if isinstance(a, str) and (a in ALLERGENS or a in own)]
    conf = _number(dish.get("confidence"))
    name = name.strip()
    analysis = {
        "dish_name": name,
        "description": name,
        "estimated_portion": note or t("menu.restaurant_portion", locale=ctx.lang),
        "portion_reasoning": (t("menu.ocr_source", locale=ctx.lang,
                                pct=int(round(max(0.0, min(1.0, conf)) * 100)))
                              if conf is not None else ""),
        "ingredients": [],
        "allergen_flags": flags,
        "crohn_flags": [],
        "nutrition": {
            "calories": nums["kcal"],
            "protein_g": nums["protein"],
            "carbs_g": nums["carbs"],
            "fat_g": nums["fat"],
            "fiber_g": 0.0,
            "sugar_g": 0.0,
        },
        "glycemic_index": {"level": "", "note": ""},
        "overall_assessment": "",
        "_source": {"kind": "menu_ocr"},
    }
    return validate_analysis(analysis)


def act_menu_log(ctx, body: dict) -> Result:
    """``{dish: {name, kcal, protein, carbs, fat[, note, allergens]}}`` ->
    the saved meal (FullMeal), saved at once (no moderation card)."""
    from lib.app_api import err
    dish = body.get("dish")
    analysis = _menu_analysis(ctx, dish) if isinstance(dish, dict) else None
    if analysis is None:
        return err(400, "bad_request")
    return 200, _saved_meal(ctx, analysis)


# ---------------------------------------------------------------- reports --

def _link_json(link: dict) -> dict:
    return {
        "id": int(link["id"]),
        "kind": link["kind"],
        "date_from": _iso_day(link.get("date_from")),
        "date_to": _iso_day(link.get("date_to")),
        "expires_at": _iso_utc(link.get("expires_at")),
        "views": int(link.get("views") or 0),
    }


def _insights_off(ctx) -> Result | None:
    from lib import summary
    from lib.app_api import err
    return None if summary.enabled(ctx.user_id) else err(403, "unavailable")


def act_report_list(ctx, body: dict) -> Result:
    """``{}`` -> ``{links: ReportLink[], periods: number[], max}``."""
    off = _insights_off(ctx)
    if off:
        return off
    from lib import reports, summary
    full = summary.full_access(ctx.conn, ctx.user_id)
    return 200, {"links": [_link_json(ln) for ln in reports.list_links(ctx.conn, ctx.user_id)],
                 "periods": list(reports.allowed_periods(full)),
                 "max": reports.MAX_ACTIVE_LINKS}


def act_report_create(ctx, body: dict) -> Result:
    """``{kind: coach|doctor, days}`` -> ``{status, url?, link?}``; status
    is ok | bad_kind | bad_period | no_consent | too_many (as ``/report``)."""
    from lib import reports
    kind, days = body.get("kind"), body.get("days")
    if kind not in reports.KINDS:
        return 200, {"status": "bad_kind"}
    if isinstance(days, bool) or not isinstance(days, int):
        return 200, {"status": "bad_period"}
    off = _insights_off(ctx)
    if off:
        return off
    from lib import summary
    from lib.handlers.insights import _consent
    full = summary.full_access(ctx.conn, ctx.user_id)
    status, token, link = reports.create_link(
        ctx.conn, ctx.user_id, kind, days, _today_date(ctx),
        full=full, consent=_consent(ctx.conn, ctx.user_id))
    if status != "ok" or not token or not link:
        return 200, {"status": status}
    return 200, {"status": "ok", "url": reports.report_url(token),
                 "link": _link_json({**link, "views": 0})}


def act_report_revoke(ctx, body: dict) -> Result:
    """``{id}`` -> ``{ok: true}``; 404 when it is not an active link of this user."""
    from lib.app_api import _positive_id, err
    link_id = _positive_id(body)
    if link_id is None:
        return err(400, "bad_request")
    off = _insights_off(ctx)
    if off:
        return off
    from lib import reports
    if not reports.revoke_link(ctx.conn, ctx.user_id, link_id):
        return err(404, "not_found")
    return 200, {"ok": True}


# --------------------------------------------------------------- patterns --

def act_patterns(ctx, body: dict) -> Result:
    """``{}`` -> ``{status: ok|need_data|no_consent|unavailable, text}``:
    the chat's "suspicious foods" (``ins:sus``) as plain text."""
    off = _insights_off(ctx)
    if off:
        return off
    from lib import patterns, summary
    from lib.app_api import _say, err
    from lib.telegram_helpers import html_to_plain
    if not summary.full_access(ctx.conn, ctx.user_id):
        return err(403, "premium_required", _say(ctx, "insights_i.suspicious_premium"))
    analysis = patterns.find_patterns(ctx.conn, ctx.user_id, ctx.profile, _today_date(ctx))
    return 200, {"status": analysis.status,
                 "text": html_to_plain(patterns.suspicious_text(analysis, ctx.lang)).strip()}


# --------------------------------------------------------------- referral --

def act_referral_get(ctx, body: dict) -> Result:
    """``{}`` -> ``Referral`` (the chat's invite screen, ``ref:show``)."""
    from lib import flags, referrals
    from lib.app_api import err
    if not flags.is_enabled(referrals.FLAG, ctx.user_id):
        return err(403, "unavailable")
    s = referrals.summary(ctx.conn, ctx.user_id)
    return 200, {"link": s["link"], "invited": int(s["invited"]), "rewarded": int(s["rewarded"]),
                 "pending": int(s["pending"]), "bonus_days": int(s["bonus_days"]),
                 "min_days": int(s["min_days"])}


ACTIONS: dict[str, Callable[[Any, dict], Result]] = {
    "barcode_lookup": act_barcode_lookup,
    "barcode_log": act_barcode_log,
    "menu_read": act_menu_read,
    "menu_log": act_menu_log,
    "report_list": act_report_list,
    "report_create": act_report_create,
    "report_revoke": act_report_revoke,
    "patterns": act_patterns,
    "referral_get": act_referral_get,
}
