"""Offline build. Pass USDA SR Legacy ZIP and an OFF food parquet or streamed JSONL parts."""
import argparse
import csv
import html
import io
import json
from pathlib import Path
import zipfile

from lib.product_labels import automatic, draft, valid_ean, valid_panel

ROOT = Path(__file__).resolve().parents[1]


def legacy(path):
    with zipfile.ZipFile(path) as archive:
        def rows(table):
            name = next(n for n in archive.namelist() if n.endswith("/" + table + ".csv"))
            return csv.DictReader(io.TextIOWrapper(archive.open(name), "utf-8"))

        names = {r["fdc_id"]: r["description"] for r in rows("food")}
        nutrients = {key: {} for key in names}
        for item in rows("food_nutrient"):
            if item["nutrient_id"] in ("1008", "1003", "1004", "1005"):
                nutrients[item["fdc_id"]][item["nutrient_id"]] = float(item["amount"])
        existing = json.loads((ROOT / "lib/food_catalog.json").read_text())
        for key, vals in nutrients.items():
            if len(vals) != 4 or "fdc"+key in existing:
                continue
            c = draft(dict(name=names[key], unit="g", kcal=vals["1008"], protein=vals["1003"],
                           fat=vals["1004"], carbs=vals["1005"]))
            if valid_panel(c):
                yield "fdc"+key, c


def records(paths):
    for path in paths:
        if path.suffix == ".parquet":
            import pyarrow.parquet as pq
            for batch in pq.ParquetFile(path).iter_batches(batch_size=2048, columns=[
                    "code", "brands", "countries_tags", "product_name", "nutriments",
                    "product_quantity_unit", "nutrition_data_per"]):
                yield from batch.to_pylist()
        else:
            with path.open() as f:
                for line in f:
                    yield json.loads(line)


def ukraine(paths):
    for row in records(paths):
        code = row.get("code")
        if not valid_ean(code) or not (code.startswith("482") or "en:ukraine" in (row.get("countries_tags") or [])):
            continue
        names = {n["lang"]: n["text"] for n in row.get("product_name") or [] if n.get("text")}
        name = next((names[lang] for lang in ("uk", "main", "en", "ru") if names.get(lang)), "")
        unit = str(row.get("product_quantity_unit") or "").lower()
        liquid = unit in ("ml", "cl", "l", "dl") or row.get("nutrition_data_per") == "100ml"
        nutrients = {n["name"]: n["100g"] for n in row.get("nutriments") or []}
        c = draft(dict(name=html.unescape(name), brand=html.unescape(row.get("brands") or ""), unit="ml" if liquid else "g",
                       kcal=nutrients.get("energy-kcal"), protein=nutrients.get("proteins"),
                       carbs=nutrients.get("carbohydrates"), fat=nutrients.get("fat")))
        if c["name"] and automatic(code, c):
            c["aliases"] = " ".join(dict.fromkeys(v for k, v in names.items()
                                     if k in ("en", "ru", "uk") and v != name))[:200]
            yield code, c


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("usda", type=Path)
    parser.add_argument("off", type=Path, nargs="+")
    args = parser.parse_args()
    for path, rows in (("lib/usda_search.json", legacy(args.usda)),
                       ("public/data/off-ua.json", ukraine(args.off))):
        data = dict(rows)
        if not data:
            raise ValueError("Empty source")
        dest = ROOT / path
        dest.parent.mkdir(exist_ok=True)
        dest.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        print(path, len(data))
