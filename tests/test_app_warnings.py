"""The app's meal warnings: the vision prompt's allergen and crohn flags
become plain lines (lib/app_api.py ``_flag_text``)."""
from __future__ import annotations

import json

from lib.app_api import _flag_text, _flags


def test_allergen_line_is_localised_with_the_ingredient():
    f = {"allergen": "gluten", "ingredient": "хліб", "confidence": "high"}
    assert _flag_text(f, "allergen", "uk") == "⚠️ Глютен (пшениця) — у складі: хліб"  # noqa: i18n
    assert _flag_text(f, "allergen", "en").endswith(": in хліб")


def test_low_confidence_and_friendly_labels():
    low = _flag_text({"allergen": "gluten / wheat", "ingredient": "x", "confidence": "low"}, "allergen", "uk")
    assert low.startswith("⚠️ Глютен") and low.endswith("(можливо)")  # noqa: i18n
    assert "Kiwi" in _flag_text({"allergen": "kiwi", "ingredient": "x"}, "allergen", "en")


def test_crohn_and_legacy_shapes():
    assert _flag_text({"concern": "Багато клітковини", "severity": "medium", "ingredient": "капуста"},  # noqa: i18n
                      "crohn", "uk") == "Багато клітковини (капуста)"  # noqa: i18n
    assert _flag_text({"severity": "low"}, "crohn", "uk") == ""
    assert _flag_text("plain text", "allergen", "uk") == "plain text"
    assert _flag_text({"message": "old"}, "allergen", "uk") == "old"


def test_flags_reads_the_text_column():
    rows = [{"allergen": "egg", "ingredient": "omelette"}]
    assert _flags(json.dumps(rows)) == rows
    assert _flags(rows) == rows
    assert _flags(None) == [] and _flags("") == [] and _flags("{}") == []
