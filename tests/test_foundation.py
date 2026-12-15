"""Guards for the 2.0 parallel-work foundation (see WORKSTREAMS.md).

Covers the pieces every workstream relies on: per-namespace i18n files,
feature flags, numbered migrations and the extension points.
"""
import json
import os

import pytest

from lib import flags
from lib import i18n

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------- i18n namespaces ----------

def _namespace_names(lang):
    return sorted(os.path.basename(p) for p in i18n.namespace_files(lang))


def test_i18n_namespace_files_exist_in_both_languages():
    assert _namespace_names("uk") == _namespace_names("en")


def test_i18n_namespace_files_have_identical_keys():
    for name in _namespace_names("uk"):
        with open(os.path.join(ROOT, "lib", "i18n", "uk", name), encoding="utf-8") as f:
            uk = json.load(f)
        with open(os.path.join(ROOT, "lib", "i18n", "en", name), encoding="utf-8") as f:
            en = json.load(f)
        assert set(uk) == set(en), f"{name}: uk/en key sets differ: {sorted(set(uk) ^ set(en))}"


def test_i18n_merged_dictionaries_load_without_duplicate_keys():
    # _load raises on a key defined twice across files.
    i18n._dictionaries.clear()
    for lang in i18n.supported_langs():
        assert i18n._load(lang)


def test_i18n_duplicate_key_across_files_raises(tmp_path, monkeypatch):
    (tmp_path / "uk").mkdir()
    (tmp_path / "dict_uk.json").write_text(json.dumps({"a": "1"}), encoding="utf-8")
    (tmp_path / "uk" / "x.json").write_text(json.dumps({"a": "2"}), encoding="utf-8")
    monkeypatch.setattr(i18n, "_HERE", str(tmp_path))
    monkeypatch.setattr(i18n, "_dictionaries", {})
    with pytest.raises(ValueError):
        i18n._load("uk")


def test_i18n_namespace_strings_are_merged(tmp_path, monkeypatch):
    (tmp_path / "uk").mkdir()
    (tmp_path / "dict_uk.json").write_text(json.dumps({"a": "1"}), encoding="utf-8")
    (tmp_path / "uk" / "x.json").write_text(json.dumps({"x.b": "2"}), encoding="utf-8")
    monkeypatch.setattr(i18n, "_HERE", str(tmp_path))
    monkeypatch.setattr(i18n, "_dictionaries", {})
    assert i18n.t("x.b", locale="uk") == "2"
    assert i18n.t("a", locale="uk") == "1"


# ---------- feature flags ----------

def test_flags_default_off(monkeypatch):
    monkeypatch.delenv("FEATURES", raising=False)
    for name in flags.KNOWN_FLAGS:
        assert flags.is_enabled(name, 1) is False


def test_flags_on_and_testers(monkeypatch):
    monkeypatch.setenv("FEATURES", "diary_v2=on, billing=testers, memory=off")
    monkeypatch.setenv("FEATURE_TESTERS", "42, 7")
    assert flags.is_enabled("diary_v2", 1)
    assert flags.is_enabled("billing", 42)
    assert not flags.is_enabled("billing", 1)
    assert not flags.is_enabled("billing", None)
    assert not flags.is_enabled("memory", 42)


def test_flags_bad_mode_is_off(monkeypatch):
    monkeypatch.setenv("FEATURES", "growth=yes")
    assert not flags.is_enabled("growth", 1)


def test_flags_unknown_name_raises():
    with pytest.raises(KeyError):
        flags.is_enabled("no_such_flag")
