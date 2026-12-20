"""Offline review of one wave. No deployment, notification or approval actions."""
from datetime import timedelta
from math import isfinite

WAVES = ("internal", "1%", "10%", "50%", "100%")
MIN_WATCH = timedelta(hours=72)
WINDOW = timedelta(minutes=15)
CRITICAL = frozenset({"P0", "P1", "data_loss", "foreign_diary", "duplicate_charge",
                      "paid_without_premium", "critical_ai"})


def review_wave(wave, *, elapsed, incidents, monitoring_ok, requests_15m,
                errors_5xx_15m, latency_ratio, elevated_for, checks_passed):
    """Review a full rolling window. elevated_for is continuous time above 2x.

    Caller supplies unresolved incidents and a comparison with the fixed baseline.
    A successful review only identifies the next wave to present to the owner.
    """
    if wave not in WAVES:
        raise ValueError("Unknown rollout wave")
    if incidents is not None and CRITICAL.intersection(incidents):
        return "stop", None
    if monitoring_ok is not True or incidents is None:
        return "monitoring_blocked", None
    if (type(requests_15m) is not int or type(errors_5xx_15m) is not int
            or not 0 <= errors_5xx_15m <= requests_15m):
        return "monitoring_blocked", None
    if requests_15m >= 100 and 100 * errors_5xx_15m > requests_15m:
        return "pause_5xx", None
    if (type(latency_ratio) not in (float, int) or not isfinite(latency_ratio)
            or latency_ratio <= 0 or not isinstance(elevated_for, timedelta)
            or elevated_for < timedelta(0)):
        return "monitoring_blocked", None
    if latency_ratio > 2 and elevated_for >= WINDOW:
        return "pause_latency", None
    if wave == WAVES[-1]:
        return "continuous_monitoring", None
    if checks_passed is not True or not isinstance(elapsed, timedelta) or elapsed < MIN_WATCH:
        return "hold", None
    return "owner_review_required", WAVES[WAVES.index(wave) + 1]
