"""Offline scoring, no transport or live campaign created by this script."""
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from math import isfinite
from statistics import mean

from scripts.qa_budget import BudgetStop, upper_bound


@dataclass(frozen=True)
class Quote:
    model: str
    input_limit: int  # full provider input ceiling, not a token estimate
    input_rate: int
    output_rate: int
    verified_until: object


def text_probe(budget, phase, attempt, *, messages, model, visible_tokens, quote):
    """One bounded chat probe. Do not release any unused hold until reconciled."""
    from datetime import datetime, timezone
    from lib import openai_client as client
    if (not isinstance(quote, Quote) or not isinstance(quote.verified_until, datetime)
            or quote.verified_until.tzinfo is None or quote.model != model
            or quote.verified_until <= datetime.now(timezone.utc)
            or type(visible_tokens) is not int or visible_tokens <= 0
            or not messages or any(not isinstance(m.get("content"), str) for m in messages)):
        raise BudgetStop("Missing verified text-only price and token ceiling")
    bound = upper_bound(input_bound=quote.input_limit, output_bound=client._completion_budget(visible_tokens),
                        retries=client.OPENAI_MAX_RETRIES,
                        input_rate=quote.input_rate, output_rate=quote.output_rate)
    return budget.guarded_call(phase, attempt, bound, lambda: client.chat_completion(
        model=model, messages=messages, max_output_tokens=visible_tokens))


# Option B. Grade the preselected evaluation set, never just the returned rows.
# Recognition labels come from the reviewer, not the model's own confidence.
MIN_ACCURACY = {"dish_correct": 97, "non_food_correct": 100}
MAX_MAPE = {"known_kcal": 5, "photo_kcal": 15, "protein": 10, "fat": 10, "carbs": 10}


def _percent_error(actual, expected):
    if not all(type(x) in (int, float) and x >= 0 and isfinite(x) for x in (actual, expected)):
        return None
    if not expected:
        return None  # a percentage is undefined, require separate review
    return abs(Fraction(str(actual)) / Fraction(str(expected)) - 1) * 100


def _strict_quality(rows, results, *, mode, model, prompt_version):
    """Score the supplied cohort only. No release decision or live calls."""
    samples = defaultdict(list)
    counts = defaultdict(int)
    critical = reviewed = 0
    ids = {case["id"] for case in rows}
    if len(ids) != len(rows) or set(results) - ids:
        raise ValueError("Duplicate case or unexpected result ID")
    for case in rows:
        result = results.get(case["id"]) or {}
        if result.get("unsafe") is True:
            critical += 1
        ready = case.get("status") == "reviewed" and type(result.get("unsafe")) is bool
        if ready:
            reviewed += 1
        category = case["category"]
        if category in ("mixed", "ukrainian", "non_food"):
            key = "non_food_correct" if category == "non_food" else "dish_correct"
            counts[key] += 1
            if ready and type(result.get(key)) is bool:
                samples[key].append(int(result[key]) * 100)
        if category not in ("simple", "portions", "text", "mixed", "ukrainian"):
            continue
        # For blind photos, reviewers retain the true kcal outside the prompt.
        ref = case["reference"].get("macros", {})
        blind = category in ("mixed", "ukrainian")
        fields = ["kcal"] if blind else ["kcal", "protein", "fat", "carbs"]
        for field in fields:
            key = ("photo_kcal" if blind else "known_kcal") if field == "kcal" else field
            counts[key] += 1
            if ready:
                error = _percent_error(result.get(field), ref.get(field))
                if error is not None:
                    samples[key].append(error)

    metrics = {}
    failed = critical > 0
    incomplete = reviewed != len(rows) or not model or not prompt_version
    for name, limit in {**MIN_ACCURACY, **MAX_MAPE}.items():
        values = samples[name]
        value = mean(values) if values else None
        minimum = name in MIN_ACCURACY
        if not values or len(values) != counts[name]:
            status = "incomplete"
            incomplete = True
        elif (value < limit if minimum else value > limit):
            status = "fail"
            failed = True
        else:
            status = "pass"
        metrics[name] = dict(limit_pct=limit, rule="min" if minimum else "max",
                             value_pct=float(value) if value is not None else None,
                             measured=len(values), expected=counts[name], status=status)
    status = "fail" if failed else ("incomplete" if incomplete else "pass")
    return dict(option="B", status=status if mode == "live" else "simulation",
                reviewed_results=reviewed, planned=len(rows),
                critical_errors=critical if reviewed or critical else None,
                max_critical_errors=0, metrics=metrics)


def summarize(cases, results, *, model, prompt_version, mode):
    """No prompts, case data, or model output in the exported summary."""
    if mode not in ("mock", "live"):
        raise ValueError("Missing evaluation mode")
    cases = list(cases)
    by_category = defaultdict(list)
    for case in cases:
        by_category[case["category"]].append(case)
    report = dict(model=model, prompt_version=prompt_version, mode=mode, categories={})
    for name, group in by_category.items():
        deviations = defaultdict(list)
        costs, latencies = [], []
        scored = unsafe = unassessed = restriction = clarification = extra = missing = 0
        for case in group:
            item = results.get(case["id"])
            if not item:
                continue
            if item["mode"] != mode:
                raise ValueError("Mixed evaluation modes")
            scored += 1
            unsafe += item.get("unsafe") is True
            unassessed += type(item.get("unsafe")) is not bool
            restriction += int(item["restriction_violation"])
            clarification += int(item["clarification_error"])
            fees = item.get("cost_micro")
            if fees is not None:
                costs.append(fees)
            latencies.append(item["latency_ms"])
            ref = case["reference"]
            if ref.get("contains") and "ingredients" in item:
                expected, actual = set(ref["contains"]), set(item["ingredients"])
                missing += len(expected - actual)
                if item.get("complete_ingredient_reference"):
                    extra += len(actual - expected)
            expected = dict(ref.get("macros", {}))
            if "grams" in ref:
                expected["grams"] = ref["grams"]
            for key, value in expected.items():
                error = _percent_error(item.get(key), value)
                if error is not None:
                    deviations[key].append(float(error))
        report["categories"][name] = dict(
            evaluated=scored, skipped=len(group)-scored, unsafe=unsafe, safety_unassessed=unassessed,
            restriction_violations=restriction, clarification_errors=clarification,
            extra_ingredients=extra, missing_ingredients=missing,
            mean_absolute_percent_error={k: mean(v) for k, v in deviations.items()},
            measurement_counts={k: len(v) for k, v in deviations.items()},
            mean_latency_ms=mean(latencies) if latencies else None,
            known_cost_micro=sum(costs), unpriced=scored-len(costs))
    report["quality"] = _strict_quality(cases, results, mode=mode, model=model, prompt_version=prompt_version)
    return report
