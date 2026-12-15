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


# ---------- numbered migrations ----------

from lib import migrations  # noqa: E402
from lib import database as db  # noqa: E402


def _migration_source(module_name):
    with open(os.path.join(ROOT, "lib", "migrations", module_name + ".py"), encoding="utf-8") as f:
        return f.read()


def test_migration_ids_are_unique_and_inside_a_stream_range():
    ids = [i for i, _ in migrations.discover()]
    assert len(ids) == len(set(ids)), f"duplicate migration ids: {ids}"
    for i in ids:
        assert any(lo <= i <= hi for lo, hi in migrations.RANGES.values()), (
            f"migration id {i} is outside every range in lib/migrations.RANGES"
        )


def test_migration_ranges_do_not_overlap():
    spans = sorted(migrations.RANGES.values())
    for (lo1, hi1), (lo2, hi2) in zip(spans, spans[1:]):
        assert hi1 < lo2, f"ranges overlap: {(lo1, hi1)} and {(lo2, hi2)}"


def test_migrations_define_up_and_use_idempotent_ddl():
    import importlib
    import re
    for _, name in migrations.discover():
        module = importlib.import_module(f"lib.migrations.{name}")
        assert callable(getattr(module, "up", None)), f"{name}: no up(cur)"
        src = _migration_source(name).upper()
        assert "DROP " not in src, f"{name}: DROP is not allowed in migrations"
        for stmt in re.findall(r"CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)\b[^;\"]*", src):
            assert "IF NOT EXISTS" in stmt, f"{name}: CREATE without IF NOT EXISTS: {stmt[:80]}"
        for stmt in re.findall(r"ADD\s+COLUMN\b[^;\"]*", src):
            assert "IF NOT EXISTS" in stmt, f"{name}: ADD COLUMN without IF NOT EXISTS: {stmt[:80]}"


def test_schema_version_follows_migrations():
    assert db.SCHEMA_VERSION == db._BASE_SCHEMA_VERSION + migrations.version_suffix()
    if not migrations.discover():
        assert migrations.version_suffix() == ""


def test_version_suffix_changes_when_a_migration_is_added(monkeypatch):
    monkeypatch.setattr(migrations, "discover", lambda: [(100, "m100_a")])
    one = migrations.version_suffix()
    monkeypatch.setattr(migrations, "discover", lambda: [(100, "m100_a"), (120, "m120_b")])
    two = migrations.version_suffix()
    assert one != two and two.startswith("+m120.")


def test_apply_all_runs_in_id_order(monkeypatch):
    import sys
    import types
    calls = []
    for i, name in [(120, "m120_b"), (100, "m100_a")]:
        mod = types.ModuleType(f"lib.migrations.{name}")
        mod.up = (lambda n: (lambda cur: calls.append(n)))(name)
        monkeypatch.setitem(sys.modules, f"lib.migrations.{name}", mod)
    monkeypatch.setattr(migrations, "discover", lambda: [(100, "m100_a"), (120, "m120_b")])
    migrations.apply_all(object())
    assert calls == ["m100_a", "m120_b"]


# ---------- extension points ----------

from lib import hooks  # noqa: E402


@pytest.fixture
def clean_hooks():
    hooks._reset_for_tests()
    yield
    hooks._reset_for_tests()


def test_hook_points_documented_in_module_docstring():
    for point in hooks.POINTS:
        assert f"``{point}``" in hooks.__doc__, f"{point} missing from the hooks table"


def test_hooks_unknown_point_raises(clean_hooks):
    with pytest.raises(KeyError):
        hooks.register("no.such.point", lambda: None)


def test_hooks_collect_isolates_failures(clean_hooks):
    hooks.register("meal_card.extra_rows", lambda meal, profile: [["a"]])
    hooks.register("meal_card.extra_rows", lambda meal, profile: 1 / 0)
    hooks.register("meal_card.extra_rows", lambda meal, profile: None)
    assert hooks.collect("meal_card.extra_rows", {}, {}) == [[["a"]]]


def test_hooks_first_true_stops_at_first_handler(clean_hooks):
    seen = []
    hooks.register("photo.route", lambda ctx: seen.append(1) or False)
    hooks.register("photo.route", lambda ctx: seen.append(2) or True)
    hooks.register("photo.route", lambda ctx: seen.append(3) or True)
    assert hooks.first_true("photo.route", {}) is True
    assert seen == [1, 2]


def test_openai_guard_blocks_chat_completion(clean_hooks, monkeypatch):
    from lib import openai_client

    class Blocked(Exception):
        pass

    def cap(model, kind):
        raise Blocked(kind)

    hooks.register("openai.before_call", cap)
    called = []
    monkeypatch.setattr(openai_client, "get_client", lambda: called.append(1))
    with pytest.raises(Blocked):
        openai_client.chat_completion(model="m", messages=[], max_output_tokens=10)
    assert called == []


def test_openai_guard_blocks_transcription(clean_hooks, monkeypatch):
    from lib import openai_voice

    def cap(model, kind):
        raise RuntimeError(kind)

    hooks.register("openai.before_call", cap)
    monkeypatch.setattr(openai_voice, "get_client", lambda: pytest.fail("client must not be used"))
    with pytest.raises(RuntimeError, match="transcribe"):
        openai_voice.transcribe_voice(b"x")
