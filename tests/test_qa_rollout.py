from datetime import timedelta

import pytest

from scripts.qa_rollout import MIN_WATCH, WAVES, review_wave


def review(wave="internal", **overrides):
    args = dict(elapsed=timedelta(hours=72), incidents=set(), monitoring_ok=True,
                requests_15m=100, errors_5xx_15m=1, latency_ratio=1.2,
                elevated_for=timedelta(0), checks_passed=True)
    return review_wave(wave, **{**args, **overrides})


def test_each_wave_needs_checks_time_and_explicit_review():
    assert WAVES == ("internal", "1%", "10%", "50%", "100%")
    assert (len(WAVES) - 1) * MIN_WATCH == timedelta(days=12)
    for current, following in zip(WAVES, WAVES[1:]):
        assert review(current, elapsed=MIN_WATCH - timedelta(seconds=1)) == ("hold", None)
        assert review(current, checks_passed=False) == ("hold", None)
        assert review(current) == ("owner_review_required", following)
    assert review("100%") == ("continuous_monitoring", None)


@pytest.mark.parametrize("code", ["P0", "P1", "data_loss", "foreign_diary",
                                  "duplicate_charge", "paid_without_premium", "critical_ai"])
def test_critical_events_always_take_priority(code):
    for wave in WAVES:
        assert review(wave, incidents={code}, monitoring_ok=False) == ("stop", None)


@pytest.mark.parametrize("values", [
    {"monitoring_ok": False}, {"incidents": None}, {"latency_ratio": float("nan")},
    {"requests_15m": None}, {"errors_5xx_15m": 101}, {"elevated_for": None}])
def test_telemetry_failure_blocks_expansion(values):
    assert review(**values) == ("monitoring_blocked", None)


def test_errors_only_above_one_percent_at_or_above_100_requests():
    assert review(requests_15m=99, errors_5xx_15m=2)[0] == "owner_review_required"
    assert review(requests_15m=100, errors_5xx_15m=1)[0] == "owner_review_required"
    assert review(requests_15m=100, errors_5xx_15m=2) == ("pause_5xx", None)
    assert review(requests_15m=199, errors_5xx_15m=2) == ("pause_5xx", None)


def test_sustained_latency_only():
    assert review(latency_ratio=2, elevated_for=timedelta(minutes=15))[0] == "owner_review_required"
    assert review(latency_ratio=2.1, elevated_for=timedelta(seconds=899))[0] == "owner_review_required"
    assert review(latency_ratio=2.1, elevated_for=timedelta(minutes=15)) == ("pause_latency", None)
