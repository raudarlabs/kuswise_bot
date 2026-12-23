"""Independent open indexes. Merge ranked hits at request time, never diary data."""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from lib import off, product_labels as labels

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"off": ROOT / "public/data/off-ua.json", "usda": ROOT / "lib/usda_search.json"}
# Ukrainian names for basic USDA foods, by FDC code: [name, synonyms, top?]
# (Ukrainian and Russian word forms people type; top = 1 marks the plain
# food a common word means, e.g. pork loin for "pork"). Kept apart from
# the generated usda_search.json, so a rebuild keeps them.
UK_NAMES = ROOT / "lib/data/usda_uk.json"


@lru_cache(maxsize=2)
def records(source):
    return json.loads(SOURCES[source].read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def uk_names():
    try:
        return json.loads(UK_NAMES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def norm(text):
    text = text.casefold().translate(str.maketrans("іїыё", "ииие", "'’ʼ"))  # noqa: i18n
    return " ".join(re.findall(r"[^\W_]+", text))


def title(c, code=None, lang="en"):
    uk = uk_names().get(code) if code and lang != "en" else None
    if uk:
        return uk[0]
    return c["name"] + (" · " + c["brand"] if c["brand"] and c["brand"].casefold() not in c["name"].casefold() else "")


def _uk_text(source, code):
    uk = uk_names().get(code) if source == "usda" else None
    return (" " + uk[0] + " " + (uk[1] if len(uk) > 1 else "")) if uk else ""


def _fit(text, terms):
    """How well every query word fits: 0 all whole words, 1 all at a word's
    start (a word inside a longer one is only 1), 2 some only inside a word."""
    words = text.split()
    worst = 0
    for t in terms:
        if t in words:
            continue
        worst = max(worst, 1 if any(w.startswith(t) for w in words) else 2)
    return worst


def key(source, code, card):
    digest = hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()[:16]
    return f"{source}:{code}:{digest}"


@lru_cache(maxsize=1)
def index():
    return [(norm(title(c) + _uk_text(source, code) + " " + c.get("aliases", "") + " " + code), source, code, c)
            for source in SOURCES for code, c in records(source).items()
            if code not in off.VERIFIED_BARCODES and not (source == "off" and labels.store_code(code))]


def matching(ctx, body):
    from lib.app_api import err
    q = norm(labels.clean(body.get("q"), 80))
    if len(q) < 2:
        return 200, {"items": []}
    if len(q.split()) > 12:
        return err(400, "bad_request")
    with ctx.conn.cursor() as cur:
        cur.execute("""SELECT p.ean,p.card,p.submitted,a.card,a.state,p.updated_at
                    FROM product_labels p LEFT JOIN agreed_products a USING(ean) WHERE p.user_id=%s
                    UNION ALL SELECT ean,NULL,NULL,card,state,updated_at FROM agreed_products a WHERE NOT EXISTS
                    (SELECT 1 FROM product_labels p WHERE p.user_id=%s AND p.ean=a.ean)
                    ORDER BY 6 DESC""", (ctx.user_id, ctx.user_id))
        # The same choice as by barcode (``product_labels.find``): what somebody else typed
        # never replaces a product of the open base.
        user_rows = [(ean, *labels.chosen((own, sent) if own else None, (card, state) if card else None))
                     for ean, own, sent, card, state, _ in cur.fetchall()
                     if own or state != "manual" or labels.store_code(ean) or ean not in records("off")]
    seen = {r[0] for r in user_rows}
    personal = [(norm(title(c)+" "+code), source, code, c) for code, c, source in user_rows]
    hits = []
    terms = q.split()
    for rows in (personal, index()):
        for text, source, code, c in rows:
            if source == "off" and code in seen:
                continue
            if not all(word in text for word in terms):
                continue
            # Whole words first. Then a generic food with a Ukrainian name
            # before packaged products that match as well (sour cream first,
            # then brands), its plain "top" row first; untranslated USDA
            # rows after both.
            row = uk_names().get(code) if source == "usda" else None
            uk = row is not None
            starts = text.startswith(q) or (uk and norm(row[0]).startswith(q))
            size = len(row[0]) if uk else len(text)
            top = uk and len(row) > 2 and bool(row[2])
            rank = (source not in ("private", "pending"), _fit(text, terms), source == "usda" and not uk,
                    not uk, not top, not starts, size)
            hits.append((rank, source, code, c))
    # The app filters these rows again by name + aliases, so the Ukrainian
    # name and synonyms travel in aliases too.
    items = [dict(code=key(source, code, c), name=title(c, code, ctx.lang),
                  aliases=(c.get("aliases", "") + _uk_text(source, code) + " " + code).strip(),
                  source=source, grams=100, **{k: c[k] for k in (*labels.FIELDS, "unit")})
             for _, source, code, c in sorted(hits, key=lambda r: r[0])[:16]]
    return 200, {"items": items}


def resolve(ctx, token):
    parts = token.split(":")
    if len(parts) != 3:
        return None
    source, code, _ = parts
    if source in SOURCES:
        c = records(source).get(code)
    elif labels.valid_ean(code):
        p = labels.personal(ctx, code)
        if not p or p["source"] != source:
            return None
        n = p["per_100g"]
        c = dict(name=p["name"], brand=p["brand"], unit=p["unit"], kcal=n["calories"],
                 protein=n["protein_g"], fat=n["fat_g"], carbs=n["carbs_g"], **p.get("label_data", {}),
                 **({"pack": p["pack_g"]} if p["pack_g"] else {}), **({"drink": True} if p["drink"] else {}))
    else:
        return None
    if not c or key(source, code, c) != token:
        return None
    from lib.nutrient_details import table
    row = table(source).get(code, {}) if source in SOURCES else c.get("details", {})
    extra = {k:c[k] for k in ("composition","details") if k in c}
    return dict(name=title(c, code, getattr(ctx, "lang", "en")), unit=c["unit"], label_data=extra), [c[k] for k in labels.FIELDS] + [row.get("fiber", 0), row.get("sugar", 0)]


def gap(ctx, ean, reason):
    """Count real misses without identities, photos, search strings or timestamps."""
    if not labels.valid_ean(ean):
        return
    try:
        with ctx.conn.cursor() as cur:
            cur.execute("""INSERT INTO product_gaps(day,ean,reason) VALUES(current_date,%s,%s)
                        ON CONFLICT(day,ean,reason) DO UPDATE SET hits=product_gaps.hits+1""",
                        (ean, reason))
            cur.execute("DELETE FROM product_gaps WHERE day < current_date - 30")
        ctx.conn.commit()
    except Exception:
        ctx.conn.rollback()
