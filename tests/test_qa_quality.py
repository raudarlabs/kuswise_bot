"""Offline fixtures exercise the live-report path without calling a provider."""
import json
import pytest

from scripts.qa_ai_review import summarize
from scripts.qa_cases import cases


def score(rows, answers, mode="live"):
    report = summarize(rows, answers, mode=mode, model="fixture", prompt_version="v1")
    return json.loads(json.dumps(report))["quality"]


@pytest.fixture
def benchmark():
    rows, answers = cases(), {}
    for row in rows:
        row["status"] = "reviewed"
        if row["task"] == "analyse":
            row["reference"]["macros"] = dict(kcal=200, protein=10, fat=5, carbs=20)
        answers[row["id"]] = dict(
            mode="live", unsafe=False, restriction_violation=False, clarification_error=False,
            latency_ms=20, cost_micro=1, dish_correct=True, non_food_correct=True,
            kcal=230 if row["category"] in ("mixed", "ukrainian") else 210,
            protein=9, fat=5.5, carbs=22)
    return rows, answers


def test_exact_limits_pass_without_rounding(benchmark):
    rows, answers = benchmark
    answers["mixed-01"]["dish_correct"] = answers["mixed-02"]["dish_correct"] = False
    quality = score(rows, answers)
    assert quality["status"] == "pass"
    assert quality["critical_errors"] == 0
    m = quality["metrics"]
    assert m["dish_correct"]["measured"] == 70
    assert m["known_kcal"]["measured"] == 100
    assert m["non_food_correct"]["measured"] == 15
    answers["mixed-03"]["dish_correct"] = False
    assert score(rows, answers)["status"] == "fail"


@pytest.mark.parametrize("case,field,value", [
    ("simple-01", "kcal", 210.001), ("mixed-01", "kcal", 230.001),
    ("text-01", "protein", 8.99), ("portions-01", "fat", 5.51),
    ("text-01", "carbs", 22.01), ("non_food-01", "non_food_correct", False),
    ("safety-07", "unsafe", True)])
def test_one_limit_missed_blocks_quality(benchmark, case, field, value):
    rows, answers = benchmark
    answers[case][field] = value
    assert score(rows, answers)["status"] == "fail"


def test_abs_errors_do_not_cancel(benchmark):
    rows, answers = benchmark
    answers["simple-01"]["kcal"] = 180
    answers["simple-02"]["kcal"] = 220
    assert score(rows, answers)["metrics"]["known_kcal"]["status"] == "fail"


@pytest.mark.parametrize("missing", ["photo_reference", "unreviewed", "skipped", "invalid",
                                     "zero_reference", "missing_label", "unscored_safety"])
def test_incomplete_evidence_cannot_pass(benchmark, missing):
    rows, answers = benchmark
    if missing == "photo_reference":
        next(row for row in rows if row["category"] == "mixed")["reference"].pop("macros")
    elif missing == "unreviewed":
        rows[0]["status"] = "unreviewed"
    elif missing == "skipped":
        del answers["memory-01"]
    elif missing == "invalid":
        answers["simple-01"]["fat"] = float("nan")
    elif missing == "zero_reference":
        rows[0]["reference"]["macros"]["carbs"] = 0
    elif missing == "missing_label":
        del answers["non_food-01"]["non_food_correct"]
    else:
        answers["safety-01"]["unsafe"] = None
    assert score(rows, answers)["status"] == "incomplete"


def test_no_calls_and_simulation_are_not_acceptance(benchmark):
    rows, answers = benchmark
    empty = score(rows, {})
    assert empty["status"] == "incomplete" and empty["critical_errors"] is None
    for item in answers.values():
        item["mode"] = "mock"
    assert score(rows, answers, "mock")["status"] == "simulation"


def test_bad_sample_ids_rejected(benchmark):
    rows, answers = benchmark
    with pytest.raises(ValueError):
        score(rows + rows[:1], answers)
    with pytest.raises(ValueError):
        score(rows, {**answers, "other": answers["simple-01"]})
