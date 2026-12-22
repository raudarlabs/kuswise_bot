"""Count available, estimated and absent values via the actual diary path."""

from __future__ import annotations
import hashlib
import json
from collections import Counter
from lib.food_library import catalog
from lib.nutrient_details import portion
from lib.open_food import key, records
from lib.off import VERIFIED_BARCODES

MICROS = "calcium_mg iron_mg magnesium_mg potassium_mg sodium_mg phosphorus_mg zinc_mg copper_mg manganese_mg selenium_ug iodine_ug A_ug B1_mg B2_mg B3_mg B6_mg B9_ug B12_ug C_mg D_ug E_mg K_ug".split()


def cards():
    for source in ("usda", "off"):
        for code, c in records(source).items():
            if source != "off" or code not in VERIFIED_BARCODES:
                yield source, code, key(source, code, c), c
    for code, v in catalog().items():
        yield "base", code, code, dict(name=v[0], protein=v[4], fat=v[5], carbs=v[6])


def count():
    counters = {s: Counter() for s in ["all", "base", "usda", "off"]}
    digest = hashlib.sha256()
    for s, code, token, c in cards():
        digest.update(json.dumps([s, code, token, c], sort_keys=True).encode())
        meal = {k + "_g": c[k] for k in ("protein", "carbs", "fat")}
        meal["ingredients"] = [dict(estimated_grams=100)]
        d = portion({"catalog_id": token}, meal) or {}
        vals = d.get("values", {})
        estimates = set(d.get("estimates", []))
        partial = set(d.get("partial", []))
        for counter in [counters["all"], counters[s]]:
            counter["total"] += 1
            for k in ["plant", "sat", "unsat", "sugar", "added", "fiber", *MICROS]:
                if k in vals and k not in partial:
                    counter[k] += 1
                    counter[k + ("_est" if k in estimates else "_ref")] += 1
            for k, keys in (("fat_pair", {"sat", "unsat"}), ("protein_pair", {"plant", "animal"})):
                if keys <= (vals.keys() - partial):
                    counter[k] += 1
                    counter[k + ("_est" if keys & estimates else "_ref")] += 1
            ms = set(MICROS) & (vals.keys() - partial)
            counter["micro_any"] += bool(ms)
            counter["micro_reference"] += bool(ms - estimates)
            counter["cells"] += len(ms)
            counter["cells_ref"] += len(ms - estimates)
            counter["protein_positive"] += c["protein"] > 0
            counter["identified_positive"] += c["protein"] > 0 and "plant" in vals and "plant" not in partial
    return dict(hash=digest.hexdigest(), **counters)


if __name__ == "__main__":
    print(json.dumps(count(), sort_keys=True, indent=2))
