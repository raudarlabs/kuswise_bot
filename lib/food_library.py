"""Private meal shortcuts, keyed by the authenticated profile. No model calls."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from lib import diary, meal_photos
from lib.personalization import _portion_grams_from_analysis

NUTRIENTS = ("calories", "protein_g", "fat_g", "carbs_g", "fiber_g", "sugar_g")


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name("food_catalog.json").read_text(encoding="utf-8"))


def product(code, lang):
    uk, en, aliases, kcal, protein, fat, carbs, *_ = catalog()[code]
    drink = code.startswith("stella-")
    return dict(code=code, name=en if lang == "en" else uk, aliases=" ".join((uk, en, aliases)),
                grams=100, unit="ml" if drink else "g", kcal=kcal, protein=protein, fat=fat, carbs=carbs)


def identity(item):
    return item.get("product") or _key(item["name"])


def _key(name):
    return " ".join(re.findall(r"\w+", name.casefold()))


@lru_cache(maxsize=1)
def catalog_names():
    return {_key(name): code for code, row in catalog().items() for name in row[:2]}


def amount_of(a):
    """Grams or millilitres logged. A scanned drink has them only in the portion text."""
    ml = re.fullmatch(r"(\d{1,4}) ml", str(a.get("estimated_portion") or "")) if a.get("portion_unit") == "ml" else None
    return round(_portion_grams_from_analysis(a) or a.get("off_amount") or a.get("label_amount")
                 or (ml and int(ml[1])) or 0)


def split(a):
    """The foods of a dish saved as several («oatmeal, honey, americano»), or [].
    A row left at 0 g without calories is not one of them. A row with calories
    but no weight cannot be resized, so such a dish keeps its single weight."""
    if a.get("portion_unit") == "ml" or a.get("off_amount") or a.get("label_amount") or a.get("label_data"):
        return []
    out = []
    for ing in a.get("ingredients") or []:
        if not isinstance(ing, dict):
            return []
        grams, kcal = float(ing.get("estimated_grams") or 0), float(ing.get("estimated_calories") or 0)
        if grams <= 0 and kcal <= 0:
            continue
        if grams <= 0 or not str(ing.get("name") or "").strip():
            return []
        out.append(ing)
    return out if len(out) > 1 else []


def _whole(ing):
    return max(1, round(float(ing["estimated_grams"])))


def parts_of(a):
    from lib import ingredient_macros
    foods = split(a)
    macros = foods and ingredient_macros.rows_json(dict(a, ingredients=foods)) or [{}] * len(foods)
    return [dict(name=str(i["name"]).strip()[:80], grams=_whole(i),
                 kcal=round(float(i.get("estimated_calories") or 0), 2), **of) for i, of in zip(foods, macros)]


def _resize(a, grams):
    """The dish with its own weight for every food of ``parts_of``. 0 leaves that food out."""
    from lib.app_api import _scaled
    foods = split(a)
    if (not foods or not isinstance(grams, list) or len(grams) != len(foods)
            or any(type(g) is not int or not 0 <= g <= 5000 for g in grams) or not 0 < sum(grams) <= 5000):
        return None
    if grams == [_whole(i) for i in foods]:
        return a
    # A weight nobody touched keeps its exact value, not the rounded one.
    exact = [i["estimated_grams"] if g == _whole(i) else g for i, g in zip(foods, grams)]
    out = _scaled(dict(a, ingredients=foods), exact)
    if out and 0 in grams:
        out["ingredients"] = [i for i in out["ingredients"] if i["estimated_grams"]]
        out.pop("_dish", None)
    return out


def distance(x, y):
    d = abs(x - y)
    return min(d, 1440 - d)


def suggestion(rows, now, hidden=()):
    """Rank actual co-occurrences, not combinations of unrelated popular foods."""
    today = now.date()
    minute = now.hour * 60 + now.minute
    logged = set()
    sessions = defaultdict(list)
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day == today:
            logged.add(row["type"])
        elif today - timedelta(days=14) <= day < today and row["minute"] is not None:
            sessions[day, row["type"]].append(row)
    groups = defaultdict(dict)
    for (day, kind), items in sessions.items():
        if kind in logged:
            continue
        batches = []
        for item in sorted(items, key=lambda r: r["minute"]):
            if not batches or item["minute"] - batches[-1][0]["minute"] > 45:
                batches.append([])
            batches[-1].append(item)
        for batch in batches:
            names = tuple(sorted(identity(r) for r in batch))
            if len(batch) > 6 or len(names) != len(set(names)) or any(r.get("product") == "stella-ua" for r in batch):
                continue
            groups[kind, names][day] = batch
    best, top = None, 0
    for (kind, names), by_day in groups.items():
        if len(by_day) < 2:
            continue
        digest = hashlib.sha256(json.dumps([kind, names]).encode()).hexdigest()
        if digest in hidden:
            continue
        nearby = {d: items for d, items in by_day.items()
                  if distance(items[0]["minute"], minute) <= 120}
        if len(nearby) < 2:
            continue
        score = sum((1.5 if (d.weekday() < 5) == (today.weekday() < 5) else 1)
                    * (1 - (today - d).days / 28)
                    * (1 - distance(items[0]["minute"], minute) / 240)
                    for d, items in nearby.items())
        if score > top:
            top = score
            best = dict(key=digest, type=kind, days=len(nearby),
                        items=[public(r) for r in nearby[max(nearby)]])
    return best


def public(item):
    return {k: v for k, v in item.items() if k not in ("minute", "date", "history_hidden")}


def _rows(ctx):
    from lib.app_api import _meal_name, _meal_time, MEAL_TYPES
    fields = ("id", "date", "meal_type", "description", "ai_raw_response", "ingredients",
              "created_at", "eaten_at", "calories", "protein_g", "fat_g", "carbs_g", "is_favorite", "photo_file_id", "history_hidden")
    with ctx.conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(fields)} FROM meals WHERE user_id=%s AND date<=%s "
                    "AND (is_favorite=1 OR id IN (SELECT id FROM meals WHERE user_id=%s AND date<=%s "
                    "ORDER BY date DESC, id DESC LIMIT 500)) ORDER BY date DESC, id DESC",
                    (ctx.user_id, ctx.today(), ctx.user_id, ctx.today()))
        rows = [dict(zip(fields, r)) for r in cur.fetchall()]
        cur.execute("SELECT hidden_food_sets FROM diary_prefs WHERE user_id=%s", (ctx.user_id,))
        hidden = (cur.fetchone() or [None])[0] or []
    photos = meal_photos.stored_ids(ctx.conn, ctx.user_id, [r["id"] for r in rows])
    out = []
    for m in rows:
        name = _meal_name(m)
        if not name:
            continue
        try:
            m["ingredients"] = json.loads(m["ingredients"] or "[]")
            date.fromisoformat(m["date"])
        except (TypeError, ValueError):
            continue
        a = diary.analysis_of_meal(m)
        code = a.get("catalog_id")
        if not isinstance(code, str) or code not in catalog():
            # "Eat it again" keeps no product code: without the name the same
            # food would get a second card.
            code = catalog_names().get(_key(name))
        clock = _meal_time(ctx, m)
        kind = str(m["meal_type"] or "").lower()
        if kind not in MEAL_TYPES:
            kind = diary.meal_type_for_hour(int(clock[:2])) if clock else "snack"
        out.append(dict(id=m["id"], name=name[:160], date=m["date"], type=kind,
                        minute=int(clock[:2])*60+int(clock[3:]) if clock else None,
                        grams=amount_of(a),
                        **({"parts": parts} if (parts := parts_of(a)) else {}),
                        unit="ml" if a.get("portion_unit") == "ml" else "g",
                        product=code,
                        has_photo=m["id"] in photos or bool(m["photo_file_id"]),
                        history_hidden=m["history_hidden"],
                        favourite=bool(m["is_favorite"]), kcal=round(m["calories"] or 0, 2),
                        protein=round(m["protein_g"] or 0, 2), fat=round(m["fat_g"] or 0, 2),
                        carbs=round(m["carbs_g"] or 0, 2)))
    return out, hidden


def library(ctx, body):
    now = diary.local_dt(ctx.profile)
    rows, hidden = _rows(ctx)
    usual = suggestion([r for r in rows if not r["history_hidden"]], now, hidden)
    recent, favourites = {}, {}
    for r in rows:
        key = identity(r)
        if not r["history_hidden"]:
            item = recent.setdefault(key, dict(public(r), count=0))
            item["count"] += 1
        if r["favourite"]:
            favourites.setdefault(key, public(r))
    for key, row in recent.items():
        row["favourite"] = key in favourites
    return 200, dict(history=list(recent.values()), favourites=list(favourites.values()),
                     usual=usual, type=diary.meal_type_for_hour(now.hour),
                     catalog=[product(code, ctx.lang) for code in catalog()])


def unfavourite(ctx, body):
    """Remove every saved occurrence behind this one deduplicated card."""
    return _remove_card(ctx, body, history=False)


def hide_history(ctx, body):
    """Hide existing occurrences only. A new log will appear in history again."""
    return _remove_card(ctx, body, history=True)


def _remove_card(ctx, body, *, history):
    from lib.app_api import err
    mid = body.get("id")
    if type(mid) is not int or not 0 < mid < 2**63:
        return err(400, "bad_request")
    rows, _ = _rows(ctx)
    target = next((r for r in rows if r["id"] == mid), None)
    if target is None:
        return err(404, "not_found")
    if history:
        # The card stands for the newest entry by DATE, so entries behind it may
        # have higher ids (a meal added for yesterday). Newer ones stay: they
        # were saved after this library was opened. No update to other
        # accounts, favourite flags or actual diary totals.
        ids = [r["id"] for r in rows[rows.index(target):] if identity(r) == identity(target)]
        with ctx.conn.cursor() as cur:
            cur.execute("UPDATE meals SET history_hidden=true WHERE user_id=%s AND id=ANY(%s)",
                        (ctx.user_id, ids))
        ctx.conn.commit()
        return 200, {"hidden": True}
    ids = [r["id"] for r in rows if r["favourite"] and identity(r) == identity(target)]
    with ctx.conn.cursor() as cur:
        cur.execute("UPDATE meals SET is_favorite=0 WHERE user_id=%s AND id=ANY(%s)",
                    (ctx.user_id, ids))
    ctx.conn.commit()
    return 200, {"favourite": False}


def hide(ctx, body):
    from lib.app_api import err
    key = body.get("key")
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
        return err(400, "bad_request")
    rows, hidden = _rows(ctx)
    current = suggestion([r for r in rows if not r["history_hidden"]], diary.local_dt(ctx.profile), hidden)
    if not current or current["key"] != key:
        return err(404, "not_found")
    with ctx.conn.cursor() as cur:
        cur.execute("INSERT INTO diary_prefs(user_id, hidden_food_sets) VALUES (%s,ARRAY[%s]::text[]) "
                    "ON CONFLICT(user_id) DO UPDATE SET hidden_food_sets="
                    "array_append(diary_prefs.hidden_food_sets, %s)", (ctx.user_id, key, key))
    ctx.conn.commit()
    return 200, {"hidden": True}


def _prepare(ctx, item):
    from lib.app_api import _meal_name
    if not isinstance(item, dict):
        return None
    amount = item.get("grams")
    if type(amount) is not int or not 0 <= amount <= 5000:
        return None
    code, mid = item.get("code"), item.get("id")
    if code is not None:
        if mid is not None or not isinstance(code, str) or len(code) > 100 or not amount:
            return None
        if code in catalog():
            p, values = product(code, ctx.lang), catalog()[code][3:]
        else:
            from lib.open_food import resolve
            match = resolve(ctx, code)
            if not match:
                return None
            p, values = match
        nutrition = {k: round(v * amount / 100, 2) for k, v in zip(NUTRIENTS, values)}
        return dict(**({"label_data":p["label_data"],"label_amount":amount} if p.get("label_data") else {}),
                    dish_name=p["name"], description=p["name"], catalog_id=code,
                    portion_unit=p["unit"], estimated_portion=f"{amount} {p['unit']}",
                    ingredients=[dict(name=p["name"], estimated_grams=amount,
                                      estimated_calories=nutrition["calories"])], nutrition=nutrition), ""
    if type(mid) is not int or not 0 < mid < 2**63:
        return None
    m = diary.get_meal(ctx.conn, mid, ctx.user_id)
    if not m:
        return None
    a = diary.analysis_of_meal(m)
    a["dish_name"] = _meal_name(m)
    if item.get("parts") is not None:
        a = _resize(a, item["parts"])
        return (a, m.get("photo_file_id") or "") if a else None
    base = amount_of(a)
    if amount != base:
        if not base or not amount:
            return None
        factor = amount / base
        for ing in a.get("ingredients") or []:
            if isinstance(ing, dict):
                for k in ("estimated_grams", "estimated_calories"):
                    if ing.get(k):
                        ing[k] = round(float(ing[k]) * factor, 2)
        if "label_amount" in a:
            a["label_amount"] = amount
        if "off_amount" in a:
            a["off_amount"] = amount
        a["estimated_portion"] = f"{amount} " + ("ml" if a.get("portion_unit") == "ml" else "g")
        a["nutrition"] = {k: round(float(m[k]) * factor, 2) for k in NUTRIENTS}
    return a, m.get("photo_file_id") or ""


def save(ctx, body):
    """Validate all inputs before writing. One commit for meals, totals and photos."""
    from lib.app_api import _say, err, MEAL_TYPES
    from lib.handlers import diary as handler
    from lib import wellbeing
    from lib.security import validate_analysis
    items, kind = body.get("items"), body.get("type")
    if not isinstance(items, list) or not 1 <= len(items) <= 6 or kind not in MEAL_TYPES:
        return err(400, "bad_request")
    ready = [_prepare(ctx, v) for v in items]
    if None in ready:
        return err(400, "bad_request")
    if any(validate_analysis(a) is None for a, _ in ready):
        return err(400, "bad_request", _say(ctx, "meal_edit.too_much"))
    now = datetime.now(timezone.utc)
    ids = []
    for (analysis, file_id), row in zip(ready, items):
        saved = handler.save_analysed(ctx.conn, ctx.user_id, ctx.profile, analysis,
                                      json.dumps(analysis, ensure_ascii=False), note="", file_id=file_id,
                                      meal_type=kind, draft_time=now)
        ids.append(saved["meal_id"])
        if row.get("id"):
            with ctx.conn.cursor() as cur:
                cur.execute("INSERT INTO meal_photos (meal_id,user_id,jpeg,created_at) "
                            "SELECT %s,user_id,jpeg,%s FROM meal_photos WHERE meal_id=%s AND user_id=%s",
                            (ids[-1], now.isoformat(), row["id"], ctx.user_id))
    ctx.conn.commit()
    for a, _ in ready:
        handler._after_save(ctx.conn, ctx.user_id, ctx.profile, a)
    wellbeing.plan_after_app_save(ctx.conn, ctx.user_id, ids[-1])
    return 200, {"ids": ids}
