"""Protein, carbs and fat of each food in a dish. No model calls.

A stored row has only its weight and calories, so changing one weight used to
scale every macro of the dish by the calories: an extra egg added carbs. Here
the dish's own totals are divided between its rows: a row with a known name
takes the usual make-up of such a food at its calories, the others share what
is left, and then every macro is fitted to its recorded total. The recorded
totals are never changed by this, only divided.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from functools import lru_cache
from statistics import median

ENERGY = {"protein_g": 4.0, "carbs_g": 4.0, "fat_g": 9.0}
MACROS = tuple(ENERGY)
KEYS = MACROS + ("fiber_g", "sugar_g")
_FLOOR = 0.002  # share of a row's energy no macro starts below, so the totals can always be reached

# How a food was prepared or looks says little about what it is.
_PREP = re.compile(
    r"^(варен(?!ик)|відвар|отвар|смажен|жарен|запеч|запек|тушко|тушен|свіж|свеж|сир(ий|а|е|і)$|сыр(ой|ая|ое|ые)$|нарізан|нарезан|"  # noqa: i18n
    r"терт|подрібн|приготов|готов|велик|маленьк|домашн|звичайн|трохи|шматоч|скибк|скибоч|порці|"  # noqa: i18n
    r"boiled|cooked|fried|baked|roasted|steamed|fresh|raw|sliced|grated|chopped|small|large|piece|slice)")
_LINK = re.compile(r"\s(?:з|зі|із|с|со|в|у|на|без|до|для|with|in|on|without|for)\s|[,(]", re.IGNORECASE)  # noqa: i18n


def _words(text):
    from lib.open_food import norm
    return [w for w in norm(text).split() if len(w) > 2 or w == "сир"]  # noqa: i18n


def _alike(a, b):
    """The same word in another form: «банан» / «банани», «куряча» / «курячого»."""  # noqa: i18n
    n = max(3, min(5, min(len(a), len(b)) - 1))
    return a[:n] == b[:n]


# Other names people and the model use for a listed food: appended to its text.
_ALSO = {
    "168910": "пенне фузіллі фузілі рігатоні метелики спагеті вермішель локшина паста лапша penne fusilli noodles",  # noqa: i18n
    "169737": "пенне фузіллі фузілі рігатоні метелики спагеті вермішель локшина паста лапша penne fusilli noodles",  # noqa: i18n
}
# Everyday dishes the list has no plain entry for: kcal, protein, carbs, fat, fibre, sugar per 100 g.
# Typical home recipes. Only the proportions matter: a row keeps its own calories.
_DISHES = {
    "котлета куряча панірована курица": (220, 17, 11, 12, 0.8, 0.8),  # noqa: i18n
    "котлета мʼясна свинина яловичина фрикадельки тефтелі мясная": (240, 15, 9, 16, 0.6, 1),  # noqa: i18n
    "котлета овочева овощная": (165, 4.5, 20, 7.5, 3, 3),  # noqa: i18n
    "котлета рибна рыбная": (190, 13, 13, 9.5, 0.8, 1),  # noqa: i18n
    "риба біла філе рыба белая": (110, 22, 0, 2, 0, 0),  # noqa: i18n
    "омлет яйця яєчня скрембл омлет яичница": (155, 10.5, 1.2, 12, 0, 1),  # noqa: i18n
    "соус песто": (450, 5, 6, 45, 1.5, 1.5),  # noqa: i18n
    "соус вершковий білий бешамель сливочный": (180, 3, 7, 15.5, 0.2, 3),  # noqa: i18n
    "заправка салатна вершкова майонезна": (400, 1.5, 6, 41, 0.2, 4),  # noqa: i18n
    "олія рослинна масло растительное": (884, 0, 0, 100, 0, 0),  # noqa: i18n
    "сочевиця варена чечевица": (116, 9, 20, 0.4, 7.9, 1.8),  # noqa: i18n
    "печиво пісочне печенье": (480, 6, 64, 22, 1.5, 22),  # noqa: i18n
    "равіолі сир равиоли": (190, 8, 26, 6, 1.6, 2),  # noqa: i18n
    "суп овочевий овощной": (45, 1.5, 7, 1.2, 1.4, 2.2),  # noqa: i18n
    "буженина": (200, 25, 1, 10.5, 0, 0.5),  # noqa: i18n
    "борщ": (45, 2, 5.5, 1.7, 1.3, 2.5),  # noqa: i18n
    "сирники сырники": (210, 13, 20, 8.5, 0.6, 7),  # noqa: i18n
    "вареники картопля вареники картошка": (180, 5, 31, 4, 1.8, 1.2),  # noqa: i18n
    "пельмені мʼясо пельмени": (240, 11, 26, 10, 1.2, 1),  # noqa: i18n
    "голубці голубцы": (110, 6, 9, 5.5, 1.5, 2.5),  # noqa: i18n
    "плов мʼясо": (180, 7, 22, 7, 1, 1),  # noqa: i18n
    "олівʼє салат оливье": (170, 5, 9, 12.5, 1.6, 2.5),  # noqa: i18n
    "вінегрет винегрет": (100, 1.6, 9.5, 6, 2.5, 4),  # noqa: i18n
    "деруни драники": (220, 4, 23, 12.5, 2, 1.2),  # noqa: i18n
    "ньокі ньокки": (150, 3.8, 32, 0.6, 2, 0.6),  # noqa: i18n
    "зелень листова шпинат мангольд": (30, 2.9, 4, 0.5, 2.5, 0.6),  # noqa: i18n
    "капуста тушкована тушеная": (55, 2, 7, 2.3, 2.5, 4),  # noqa: i18n
    "запіканка овочева запеканка": (110, 5, 10, 5.5, 2, 3),  # noqa: i18n
}


@lru_cache(maxsize=1)
def _index():
    """Foods with a Ukrainian / Russian name: make-up per 100 g, and the words that name them."""
    from lib.food_library import catalog
    from lib.nutrient_details import table
    from lib.open_food import records, uk_names

    usda, details = records("usda"), table("usda")
    listed = {}
    for code, row in uk_names().items():
        card = usda.get(code)
        if card:
            extra = details.get(code, {})
            listed[code] = (row[0], " ".join((*row[:2], card["name"])), card["kcal"],
                            (card["protein"], card["carbs"], card["fat"], extra.get("fiber"), extra.get("sugar")))
    for code, (uk, en, aliases, kcal, protein, fat, carbs, *rest) in catalog().items():
        if code.startswith("fdc"):
            fibre, sugar = (*rest, None, None)[:2]
            listed.setdefault(code, (uk, " ".join((uk, en, aliases)), kcal, (protein, carbs, fat, fibre, sugar)))
    foods, words = {}, defaultdict(set)
    for code, (title, text, kcal, values) in listed.items():
        if not kcal:
            continue
        foods[code] = (float(kcal), values, _words(title))
        for word in _words(text + " " + _ALSO.get(code[3:], "")):
            words[word].add(code)
    for text, (kcal, protein, carbs, fat, fibre, sugar) in _DISHES.items():
        foods[text] = (float(kcal), (protein, carbs, fat, fibre, sugar), _words(text)[:1])
        for word in _words(text):
            words[word].add(text)
    return foods, dict(words)


@lru_cache(maxsize=4096)
def _with(word):
    """The listed foods that have this word, in any form."""
    return frozenset().union(*(codes for w, codes in _index()[1].items() if _alike(w, word)))


def _make_up(rows):
    """The usual (median) make-up per calorie of (kcal, values) rows."""
    out = []
    for i in range(len(KEYS)):
        vals = [float(v[i]) / kcal for kcal, v in rows if v[i] is not None]
        out.append(median(vals) if vals else None)
    return tuple(out)


def _search(name, density):
    from lib.nutrient_details import ingredient_code

    foods = _index()[0]
    slack = max(25.0, 0.4 * density)
    exact = foods.get(ingredient_code(name) or "")
    if exact and abs(exact[0] - density) <= slack:
        return _make_up([exact[:2]])
    words = list(dict.fromkeys(_words(name)))
    main = [w for w in words if not _PREP.match(w)]
    if not any(_with(w) for w in main):
        return None
    # A rare word says more than a common one; a word unknown to the list counts as rare.
    weight = {w: (1.0 if w in main else 0.25) * math.log(2 + len(foods) / (1 + len(_with(w)))) for w in words}
    score = defaultdict(float)
    for w in words:
        for code in _with(w):
            score[code] += weight[w]
    need = 0.5 * sum(weight[w] for w in main)
    hits = []
    for code, points in score.items():
        kcal, values, title = foods[code]
        if abs(kcal - density) > slack or sum(weight[w] for w in main if code in _with(w)) < need:
            continue
        # Words of the food's own name that were not said make it a worse guess.
        hits.append((points - 0.3 * sum(not any(_alike(t, w) for w in words) for t in title), -abs(kcal - density), code))
    if not hits:
        return None
    best = max(hits)[0]
    near = sorted((h for h in hits if h[0] >= best - 0.5), reverse=True, key=lambda h: h[1])[:5]
    return _make_up([foods[c][:2] for _, _, c in near])


@lru_cache(maxsize=4096)
def make_up(name, density):
    """(protein, carbs, fat, fibre, sugar) grams per kcal of a named food, or None."""
    name = str(name or "").strip()[:120]
    if not name or density <= 0:
        return None
    found = _search(name, density)
    head = _LINK.split(name, maxsplit=1)[0].strip()
    if found is None and head and head != name:
        found = _search(head, density)
    return found


def _num(value):
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0 else 0.0


def split(analysis):
    """Grams of every macro in each ingredient row; they add up to the dish's
    totals. None when the rows cannot carry them (no list, or no calories)."""
    rows = (analysis or {}).get("ingredients")
    nut = (analysis or {}).get("nutrition") or {}
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
        return None
    kcal = [_num(r.get("estimated_calories")) for r in rows]
    if sum(kcal) <= 0:
        return None
    totals = {k: _num(nut.get(k)) for k in KEYS}
    energy = {k: totals[k] * ENERGY[k] for k in MACROS}
    whole = sum(energy.values())
    usual = []
    for r, c in zip(rows, kcal):
        grams, added = _num(r.get("estimated_grams")), r.get("added")
        if isinstance(added, dict) and _num(added.get("calories")):
            usual.append(tuple(_num(added.get(k)) / _num(added["calories"]) for k in KEYS))
        else:
            usual.append(make_up(str(r.get("name") or ""), round(c * 100 / grams)) if grams and c else None)
    average = [energy[k] / whole if whole else 1 / 3 for k in MACROS]
    fit = [u and [max(_FLOOR, u[i] * ENERGY[k]) * c for i, k in enumerate(MACROS)] for u, c in zip(usual, kcal)]
    left = [max(0.0, energy[k] - sum(row[j] for row in fit if row)) for j, k in enumerate(MACROS)]
    # What the known foods do not explain belongs to the others; half of the dish's average keeps it sane.
    rest = [(v / sum(left) + a) / 2 if sum(left) else a for v, a in zip(left, average)]
    fit = [row or [max(_FLOOR, v) * c for v in rest] for row, c in zip(fit, kcal)]
    for j, k in enumerate(MACROS):
        size = sum(row[j] for row in fit)
        for row in fit:
            row[j] = row[j] * energy[k] / size if size else 0.0
    out = [{k: row[j] / ENERGY[k] for j, k in enumerate(MACROS)} for row in fit]
    for i, k in ((3, "fiber_g"), (4, "sugar_g")):
        # An unnamed food is taken to have the dish's own share of its carbs.
        rate = totals[k] / totals["carbs_g"] if totals["carbs_g"] else 0.0
        parts = [u[i] * c if u and u[i] is not None else o["carbs_g"] * rate for u, c, o in zip(usual, kcal, out)]
        if sum(parts) <= 0:
            parts = [o["carbs_g"] or c * 1e-6 for o, c in zip(out, kcal)]
        size = sum(parts)
        for o, p in zip(out, parts):
            o[k] = totals[k] * p / size if size else 0.0
    return out


def rows_json(analysis):
    """``split`` for the app: it previews a new weight with the same numbers."""
    rows = split(analysis)
    return rows and [{k[:-2]: round(r[k], 3) for k in MACROS} for r in rows]


