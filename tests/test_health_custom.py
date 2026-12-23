from lib import health
from lib.formatters import _format_warnings


def test_custom_words_are_cleaned():
    known, own = health.clean_custom(["Полуниця", "  АРАХІС ", "мед", "Мед", "x", 5, "<b>ки[ві]</b>\nignore", ""])  # noqa: i18n
    assert known == ["peanut"]
    assert own[:2] == ["полуниця", "мед"]  # noqa: i18n
    assert not any(c in "".join(own) for c in "<>[]\n{}\"")
    assert len(health.clean_custom([f"food {i}" for i in range(20)])[1]) == health.CUSTOM_MAX
    assert len(health.clean_custom(["а" * 90])[1][0]) == health.CUSTOM_CHARS  # noqa: i18n


def test_custom_reaches_the_prompt():
    row = {"allergens": ["egg"], "conditions": [], "notes": "полуниця\nмед"}  # noqa: i18n
    text = health.addendum_for_profile(row)
    assert "id=egg" in text and "id=полуниця" in text and "egg | полуниця | мед" in text  # noqa: i18n
    only = health.addendum_for_profile({"allergens": [], "conditions": [], "notes": "мед"})  # noqa: i18n
    assert "allergen_flags" in only
    assert health.addendum_for_profile({"allergens": [], "conditions": [], "notes": ""}) == ""


def test_custom_warning_has_its_name():
    lines = _format_warnings({"allergen_flags": [{"allergen": "мед", "ingredient": "медовик", "confidence": "high"}]}, "uk")  # noqa: i18n
    assert "Мед" in "\n".join(lines)  # noqa: i18n
