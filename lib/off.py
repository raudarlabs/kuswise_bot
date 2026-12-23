"""Verified package codes with an Open Food Facts fallback.

Open Food Facts is a free, no-API-key product database covering 3M+
packaged foods worldwide. We use the v2 product endpoint:

    https://world.openfoodfacts.org/api/v2/product/{ean}.json

The app uses strict mode to distinguish incomplete records and temporary
failures from unknown codes. Legacy callers still receive None on failure.

Public surface:
    - ``looks_like_ean(s)`` — cheap pre-flight before hitting OFF
    - ``lookup_product(ean)`` — returns a normalized dict or None

The normalized dict shape:

    {
      "ean": "5449000000996",
      "name": "Coca-Cola Original 330 ml",
      "brand": "Coca-Cola",
      "image_url": "https://...",
      "product_url": "https://world.openfoodfacts.org/product/5449...",
      "per_100g": {
          "calories":  42,
          "protein_g": 0,
          "carbs_g":   10.6,
          "fat_g":     0,
          "fiber_g":   0,
          "sugar_g":   10.6,
      },
      "serving_size_g": 330,   # may be None when unknown
    }
"""
from __future__ import annotations

import html
import math
import os
import re
from typing import Optional

import httpx


_OFF_URL_TEMPLATE = "https://world.openfoodfacts.org/api/v2/product/{ean}.json"
_HTTP_TIMEOUT = 6.0  # OFF is usually fast; cap so a slow lookup doesn't block
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # a product JSON is ~10-100 KB

# OFF asks API clients to identify themselves as "AppName/Version (contact)".
# FIX_PLAN 2.19: the old value pointed at somebody else's GitHub repo.
# Override with OFF_USER_AGENT (e.g. to add a contact e-mail).
_USER_AGENT = os.environ.get("OFF_USER_AGENT") or "KusWise/2.0 (+https://t.me/kuswise_bot)"

# Plausibility bounds per 100 g (FIX_PLAN 2.19). Pure fat is ~900 kcal and
# 100 g; anything above is a data-entry error on the open database.
_MAX_KCAL_100G = 950.0
_MAX_G_100G = 100.0
_KJ_PER_KCAL = 4.184


def looks_like_ean(s: str | None) -> bool:
    """Cheap shape check — UPC-A/E (8/12) and EAN-8/13 are all 8-13 digit codes."""
    if not s:
        return False
    s = str(s).strip()
    return bool(re.fullmatch(r"\d{8,13}", s))


def _to_float(value) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _grams(nutriments: dict, key: str) -> float:
    """Grams per 100 g of ``key``, clamped to 0..100 (missing → 0)."""
    v = _to_float(nutriments.get(key))
    if v is None or v < 0:
        return 0.0
    return round(min(v, _MAX_G_100G), 1)


def _kcal_per_100g(nutriments: dict) -> Optional[float]:
    """kcal per 100 g, or None when OFF has no usable energy value.

    FIX_PLAN 1.23: ``energy_100g`` is in kJ on OFF; it used to be read as
    kcal (4.2x too high). Order: explicit kcal, then kJ fields / 4.184.
    0 kcal is a real value (water, diet soda), checked with ``is None``.
    """
    kcal = _to_float(nutriments.get("energy-kcal_100g"))
    if kcal is None:
        for key in ("energy-kj_100g", "energy_100g"):
            kj = _to_float(nutriments.get(key))
            if kj is not None:
                kcal = kj / _KJ_PER_KCAL
                break
    if kcal is None or kcal < 0 or kcal > _MAX_KCAL_100G:
        return None
    return kcal


def _normalize(product: dict, ean: str) -> Optional[dict]:
    """Map an OFF product dict to our shape. Returns None if unusable."""
    if not isinstance(product, dict):
        return None

    nutriments = product.get("nutriments") or {}

    if not isinstance(nutriments, dict):
        return None
    kcal = _kcal_per_100g(nutriments)
    if kcal is None:
        # No usable calorie data — caller falls back to GPT analysis.
        return None

    name = str(product.get("product_name") or product.get("generic_name") or "").strip()
    if not name:
        # OFF sometimes only has localized names — try Ukrainian / English fallbacks.
        name = str(product.get("product_name_uk")
                   or product.get("product_name_ru")
                   or product.get("product_name_en")
                   or "").strip()
    if not name:
        return None

    brand = str(product.get("brands") or "").split(",")[0].strip()

    serving_size = str(product.get("serving_size") or "")
    serving_size_g = _parse_serving_size_grams(serving_size)

    return {
        "ean":           ean,
        "name":          name[:120],
        "brand":         brand[:80],
        "image_url":     product.get("image_url") or product.get("image_front_url") or "",
        "product_url":   f"https://world.openfoodfacts.org/product/{ean}",
        "per_100g": {
            "calories":  round(kcal, 1),
            "protein_g": _grams(nutriments, "proteins_100g"),
            "carbs_g":   _grams(nutriments, "carbohydrates_100g"),
            "fat_g":     _grams(nutriments, "fat_100g"),
            "fiber_g":   _grams(nutriments, "fiber_100g"),
            "sugar_g":   _grams(nutriments, "sugars_100g"),
        },
        "serving_size_g": serving_size_g,
    }


def _parse_serving_size_grams(serving_size: str) -> Optional[float]:
    """Pull a gram value out of OFF's ``serving_size`` free-text field.

    Examples seen in real OFF data: '30 g', '125g', '30g (1 bar)', '1 cup (250ml)'.
    Returns the first plausible gram value, or None.
    """
    if not serving_size:
        return None
    m = re.search(r"(\d{1,4})\s*(?:g|г|грам)", serving_size.lower())  # noqa: i18n
    if not m:
        return None
    try:
        v = float(m.group(1))
    except ValueError:
        return None
    if 1 <= v <= 5000:  # sanity range for a single serving
        return v
    return None


# Package barcodes (not the case codes) from the manufacturer's product pages.
# Each slug below also identifies an existing verified entry in food_catalog.json.
VERIFIED_BARCODES = {
    "4823097802847": "rud-sirniki",
    "4823097814727": "rud-mlyntsi-frantsuzki-z-kurkoiu",
    "4823097814710": "rud-mlyntsi-frantsuzki-z-vyshniamy",
    "4820196522652": "rud-pelmeni-100-vidsotkiv",
    "4823071509182": "rud-pelmeni-spravzhni-600g",
    "4823097812877": "rud-pelmeni-zolotyi-retsept",
    "4823097812822": "rud-super-pelmeni-zi-svynynoiu-ta-yalovychynoiu",
    "4820196520139": "rud-varenyky-z-kartopleyu-i-smazhenoyu-tsybuleyu"
}


def _rud_product(ean: str) -> dict:
    from lib.food_library import catalog, NUTRIENTS
    code = VERIFIED_BARCODES[ean]
    name, _, _, *values = catalog()[code]
    title, brand = name.rsplit(" · ", 1)
    return {
        "ean": ean, "name": title, "brand": brand, "source": "official",
        "image_url": "", "serving_size_g": None,
        "product_url": f"https://rud.ua/products/frozen-semis/{code[4:]}/",
        "per_100g": dict(zip(NUTRIENTS, values, strict=True)),
    }


class LookupUnavailable(Exception):
    """A temporary failure is not evidence that a barcode is absent."""


class IncompleteProduct(Exception):
    """The barcode exists, but its nutrition or name is unusable."""


def lookup_product(ean: str, *, strict: bool = False) -> Optional[dict]:
    """Return None on a miss. Legacy chat callers also expect None on errors."""
    if not looks_like_ean(ean):
        return None
    ean = ean.strip()
    if ean in VERIFIED_BARCODES:
        return _rud_product(ean)
    from lib.product_labels import store_code
    if store_code(ean):
        return None
    try:
        return _fetch(ean, strict)
    except (LookupUnavailable, IncompleteProduct):
        if strict:
            raise
        return None


def _fetch(ean: str, strict: bool) -> Optional[dict]:
    url = _OFF_URL_TEMPLATE.format(ean=ean)
    try:
        resp = httpx.get(
            url,
            timeout=_HTTP_TIMEOUT,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
            params={"fields": "product_name,product_name_uk,product_name_ru,product_name_en,"
                              "generic_name,brands,serving_size,nutriments,image_url,image_front_url,"
                              "product_quantity_unit,nutrition_data_per"},
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200 or len(resp.content) > _MAX_RESPONSE_BYTES:
            raise LookupUnavailable
        data = resp.json()
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise LookupUnavailable from exc

    if not isinstance(data, dict) or data.get("status") not in (0, 1):
        raise LookupUnavailable
    if data["status"] == 0:
        return None
    raw = data.get("product")
    if not isinstance(raw, dict):
        raise LookupUnavailable
    product = _normalize(raw, ean)
    if product is None:
        raise IncompleteProduct
    if strict:
        # Do not silently present unknown macros as real zeroes.
        for key in ("proteins_100g", "carbohydrates_100g", "fat_100g"):
            value = _to_float(raw["nutriments"].get(key))
            if value is None or not 0 <= value <= _MAX_G_100G:
                raise IncompleteProduct
        from lib.product_labels import automatic
        per = product["per_100g"]
        if not automatic(ean, dict(name=product["name"], unit="g", kcal=per["calories"],
                                   protein=per["protein_g"], carbs=per["carbs_g"], fat=per["fat_g"])):
            raise IncompleteProduct
    if (str(raw.get("product_quantity_unit")).lower() in ("ml", "cl", "dl", "l")
            or raw.get("nutrition_data_per") == "100ml"):
        product["unit"] = "ml"
    return product


def found_header_fields(product: dict) -> dict:
    """Keyword arguments for the ``barcode.found_header`` message.

    FIX_PLAN 2.13: name and brand come from Open Food Facts, which anyone
    can edit, and the message is sent with ``parse_mode=HTML`` — escape them
    so a product can't inject links or markup in the bot's name."""
    per = product.get("per_100g") or {}
    return {
        "name":  html.escape(str(product.get("name") or ""), quote=False),
        "brand": html.escape(str(product.get("brand") or ""), quote=False) or "—",
        "kcal":  int(round(float(per.get("calories") or 0))),
        "p":     int(round(float(per.get("protein_g") or 0))),
        "f":     int(round(float(per.get("fat_g") or 0))),
        "c":     int(round(float(per.get("carbs_g") or 0))),
    }


# ---------- Per-100g → portion math ----------

def macros_for_grams(per_100g: dict, grams: float) -> dict:
    """Scale a per-100g nutriments dict to a specific portion size.

    Returns the same shape as the analysis nutrition block so callers can
    plug straight into ``save_meal``.
    """
    factor = float(grams) / 100.0
    return {
        "calories":  round(float(per_100g.get("calories")  or 0) * factor, 1),
        "protein_g": round(float(per_100g.get("protein_g") or 0) * factor, 1),
        "carbs_g":   round(float(per_100g.get("carbs_g")   or 0) * factor, 1),
        "fat_g":     round(float(per_100g.get("fat_g")     or 0) * factor, 1),
        "fiber_g":   round(float(per_100g.get("fiber_g")   or 0) * factor, 1),
        "sugar_g":   round(float(per_100g.get("sugar_g")   or 0) * factor, 1),
    }


def product_to_analysis(product: dict, grams: float, locale: str = "en") -> dict:
    """Produce an analysis-shaped dict for a barcode meal at the chosen portion.

    Slots into the existing save_meal pipeline so post-meal flows (streaks,
    aliases, daily log) work unchanged.
    """
    from lib.i18n import t as _t
    nutrition = macros_for_grams(product["per_100g"], grams)
    name = product["name"]
    if product.get("brand"):
        name = f"{product['brand']} {name}".strip()
    g = int(round(grams))
    return {
        "dish_name":         name,
        "description":       _t("off.description_template", locale=locale, name=name, grams=g),
        "estimated_portion": _t("off.portion_template", locale=locale, grams=g),
        "portion_reasoning": _t("off.scanner_source", locale=locale, ean=product["ean"]),
        "ingredients":       [],
        "allergen_flags":    [],
        "crohn_flags":       [],
        "nutrition":         nutrition,
        "glycemic_index":    {"level": "", "note": ""},
        "overall_assessment": "",
        # Marker so we can distinguish barcode-sourced meals later.
        "_source": {"kind": "barcode", "ean": product["ean"], "grams": grams,
                              "eaten": [nutrition[k] for k in ("calories", "protein_g", "fat_g", "carbs_g")]},
        **({"label_data": product["label_data"], "label_amount": grams} if product.get("label_data") else {}),
        **({"off_amount": grams} if product.get("source") == "off" else {}),
    }
