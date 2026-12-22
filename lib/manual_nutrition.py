"""Explicit personal targets and portion totals. No model calls."""
from __future__ import annotations

import json
import math

FIELDS = ("protein", "fat", "carbs")


def parse(obj, max_grams=1000):
    if not isinstance(obj, dict) or set(obj) != set(FIELDS):
        return None
    if any(type(obj[k]) not in (float, int) or not math.isfinite(obj[k]) or not 0 <= obj[k] <= max_grams for k in FIELDS):
        return None
    return {k: round(float(obj[k]), 1) for k in FIELDS}


def set_targets(ctx, body):
    from lib.app_api import err
    from lib.database import update_profile
    obj = body.get("macros")
    macros = parse(obj)
    if obj is not None and (not macros or not 0 < energy(macros) <= 10000):
        return err(400, "bad_request")
    # "Kus calculates" also releases a calorie number typed before own macros existed.
    update_profile(ctx.conn, ctx.user_id, manual_macros=json.dumps(macros) if macros else None,
                   **({} if macros else {"energy_manual": False}))
    from lib.app_api import _body_json
    return 200, _body_json(ctx)


def energy(m):
    return round(4 * (m["protein"] + m["carbs"]) + 9 * m["fat"])


def apply(analysis, obj):
    macros = parse({k: obj.get(k) for k in FIELDS}, 500) if isinstance(obj, dict) else None
    kcal = obj.get("kcal") if isinstance(obj, dict) else None
    if macros is None or type(kcal) not in (float, int) or not math.isfinite(kcal) or not 0 <= kcal <= 5000:
        return None
    out = json.loads(json.dumps(analysis))
    old = out.get("nutrition") or {}
    out["nutrition"] = dict(old, calories=round(kcal, 1),
                            **{k+"_g": v for k,v in macros.items()})
    ingredients = out.get("ingredients") or []
    total = sum(float(r.get("estimated_calories") or 0) for r in ingredients)
    mass = sum(float(r.get("estimated_grams") or 0) for r in ingredients)
    for r in ingredients:
        fraction = (float(r.get("estimated_calories") or 0) / total if total else
                    float(r.get("estimated_grams") or 0) / mass if mass else 1 / len(ingredients))
        r["estimated_calories"] = round(kcal * fraction, 2)
    out["manual_nutrition"] = True
    return out
