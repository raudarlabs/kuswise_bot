"""Ukrainian names for basic USDA foods (lib/data/usda_uk.json): found by
a Ukrainian or Russian word, shown in Ukrainian, English for "en"."""
from __future__ import annotations

import json
from types import SimpleNamespace

from lib import open_food

CODE = "fdc167512"  # any real USDA row; the names below are the test's own


class _Cur:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a):
        pass

    def fetchall(self):
        return []


def _search(monkeypatch, q, lang="uk"):
    monkeypatch.setattr(open_food, "uk_names", lambda: {CODE: ["Тестовий фрукт", "тестфрукт тестфрукта"]})  # noqa: i18n
    open_food.index.cache_clear()
    ctx = SimpleNamespace(lang=lang, user_id=1, conn=SimpleNamespace(cursor=lambda: _Cur()))
    try:
        return open_food.matching(ctx, {"q": q})[1]["items"]
    finally:
        open_food.index.cache_clear()


def test_found_by_ukrainian_name_and_synonym(monkeypatch):
    for q in ("тестовий фрукт", "тестфрукта"):  # noqa: i18n
        items = _search(monkeypatch, q)
        assert items and items[0]["name"] == "Тестовий фрукт" and items[0]["source"] == "usda", q  # noqa: i18n


def test_english_users_see_the_usda_name(monkeypatch):
    items = _search(monkeypatch, "тестфрукт", lang="en")  # noqa: i18n
    assert items and items[0]["name"] == open_food.records("usda")[CODE]["name"]


def test_names_file_is_valid():
    names = json.loads(open_food.UK_NAMES.read_text(encoding="utf-8"))
    usda = open_food.records("usda")
    for code, row in names.items():
        assert code in usda, code
        assert isinstance(row, list) and 1 <= len(row) <= 2 and row[0].strip(), code
