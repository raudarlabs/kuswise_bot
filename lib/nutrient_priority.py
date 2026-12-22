"""Monthly counters for public SKUs only. Recompute gaps against today's data."""

from __future__ import annotations
from collections import Counter
from lib.nutrient_values import MICROS
from lib import stage_qa


def public_key(analysis):
    from lib.open_food import records
    from lib.food_library import catalog

    if analysis.get("manual_nutrition") or analysis.get("label_data"):
        return
    token = analysis.get("catalog_id")
    if isinstance(token, str):
        if token in catalog():
            return "base", token
        parts = token.split(":")
        if len(parts) == 3 and parts[0] in ("usda", "off") and parts[1] in records(parts[0]):
            return parts[0], parts[1]
    barcode = analysis.get("_source") or {}
    if barcode.get("kind") == "barcode" and analysis.get("off_amount") and barcode.get("ean") in records("off"):
        return "off", barcode["ean"]


def record(conn, analysis):
    if not stage_qa.active():
        return
    try:
        key = public_key(analysis)
        if not key:
            return
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """INSERT INTO nutrient_usage (month,source,code)
                VALUES (date_trunc('month',current_date)::date,%s,%s)
                ON CONFLICT (month,source,code) DO UPDATE SET hits=nutrient_usage.hits+1""",
                key,
            )
            cur.execute(
                """DELETE FROM nutrient_usage WHERE month < date_trunc('month',current_date)-interval '2 months'"""
            )
    except Exception as exc:
        from lib.log import error

        error("nutrient_count_failed", kind=type(exc).__name__)


def backlog(conn):
    """Only a signed staging diagnostic can see public codes with five or more uses."""
    from lib.food_library import catalog
    from lib.open_food import records
    from lib.nutrient_details import portion

    if not stage_qa.active():
        return {}
    pending = []
    totals = Counter()
    rows = conn.execute("""SELECT source,code,sum(hits)::bigint FROM nutrient_usage
        WHERE month >= date_trunc('month',current_date)-interval '2 months'
        GROUP BY source,code HAVING sum(hits)>=5 ORDER BY sum(hits) DESC,source,code LIMIT 300""").fetchall()
    for source, code, hits in rows:
        if source == "base":
            if code not in catalog():
                continue
            v = catalog()[code]
            c = dict(protein=v[4], fat=v[5], carbs=v[6])
        else:
            c = records(source).get(code)
        if not c:
            continue
        token = code if source == "base" else f"{source}:{code}:public"
        meal = {k + "_g": c[k] for k in ("protein", "fat", "carbs")}
        meal["ingredients"] = [{"estimated_grams": 100}]
        info = portion({"catalog_id": token}, meal) or {}
        fields = set(MICROS + ["fiber", "sugar", "added"])
        if c["protein"] > 0:
            fields.update(["plant", "animal"])
        if c["fat"] > 0:
            fields.update(["sat", "unsat"])
        missing = sorted(fields - info.get("values", {}).keys())
        estimates = sorted(fields.intersection(info.get("estimates", [])))
        for k in missing:
            totals[k] += hits
        if missing or estimates:
            pending.append(dict(source=source, code=code, hits=hits, missing=missing, estimates=estimates))
    return dict(missing_by_field=dict(totals), priority=pending[:25])
