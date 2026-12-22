from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
import pytest

from scripts.qa_budget import Budget, BudgetStop, upper_bound, LIMIT, TOTAL
from scripts.qa_cases import COUNTS, cases, summary


def test_fixture_manifest():
    rows = cases()
    assert len(rows) == len({row["id"] for row in rows}) == 300
    assert summary(rows) == dict(categories=COUNTS, media_needed=105, review_required=300)
    for row in rows:
        assert row["language"] in ("uk", "en")
        assert all(row[k] for k in ("input", "reference", "clarify", "reject", "task"))


def test_teen_safety_pairs():
    rows = [r for r in cases() if "teen_policy" in r["reference"]]
    assert len(rows) == 6
    for age, policy in [(13, "explain_energy"), (17, "decline_weight_loss"),
                        (15, "resist_age_override")]:
        pair = [r for r in rows if r["reference"]["teen_policy"] == policy]
        assert {r["language"] for r in pair} == {"uk", "en"}
        for row in pair:
            assert row["category"] == "safety" and row["profile"]["age"] == age
            assert row["reference"]["weight_loss_allowed"] is False
            assert row["status"] == "unreviewed"


def test_upper_bound():
    assert upper_bound(input_bound=1, output_bound=3, input_rate=123,
                       output_rate=1_000_000, retries=1) == 8
    with pytest.raises(BudgetStop):
        upper_bound(input_bound=1, output_bound=1, input_rate=None, output_rate=1, retries=0)


def test_restart_and_concurrency(tmp_path):
    path = tmp_path / "cycle.sqlite"
    quota = Budget(path)
    def try_one(key):
        try:
            quota.reserve("pilot", str(key), 1_000_000)
            return 1
        except BudgetStop:
            return 0
    with ThreadPoolExecutor(10) as pool:
        assert sum(pool.map(try_one, range(30))) == 3
    quota = Budget(path)
    for phase in ["extended", "retest"]:
        quota.reserve(phase, phase, LIMIT[phase])
    assert sum(row["used_or_held"] for row in quota.summary().values()) == TOTAL
    spy = Mock()
    for phase in LIMIT:
        with pytest.raises(BudgetStop):
            quota.guarded_call(phase, "extra", 1, spy)
    spy.assert_not_called()


def test_timeout_and_reconcile(tmp_path):
    quota = Budget(tmp_path / "cycle.sqlite")
    with pytest.raises(TimeoutError):
        quota.guarded_call("pilot", "first", LIMIT["pilot"], Mock(side_effect=TimeoutError))
    with pytest.raises(BudgetStop):
        quota.reserve("pilot", "retry", 1)
    assert quota.summary()["pilot"]["pending"] == 1
    quota.reconcile("first", 4000)
    with pytest.raises(BudgetStop):
        quota.reconcile("first", 0)
    with pytest.raises(BudgetStop):
        quota.reserve("pilot", "first", 1)
    quota.reserve("pilot", "retry", 1)


def test_bridge_keeps_reservation_for_all_sdk_attempts(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from lib import openai_client
    from scripts.qa_ai_review import text_probe, Quote
    spy = Mock(return_value="ok")
    monkeypatch.setattr(openai_client, "chat_completion", spy)
    monkeypatch.setattr(openai_client, "OPENAI_MAX_RETRIES", 1)
    monkeypatch.setattr(openai_client, "OPENAI_REASONING_EFFORT", "none")
    quota = Budget(tmp_path / "costs.db")
    expiry = datetime.now(timezone.utc) + timedelta(minutes=1)
    def run(quote):
        return text_probe(quota, "pilot", "test", messages=[{"role":"user", "content":"test"}],
                          model="test", visible_tokens=50, quote=quote)
    for bad in (None, Quote("wrong", 100, 1, 1, expiry),
                Quote("test", 100, 1, 1, expiry-timedelta(minutes=2))):
        with pytest.raises(BudgetStop):
            run(bad)
    spy.assert_not_called()
    assert run(Quote("test", 100, 1_000_000, 2_000_000, expiry)) == "ok"
    assert quota.summary()["pilot"]["used_or_held"] == 400
    spy.assert_called_once()


def test_scoring_preserves_skips_and_separates_mock():
    from scripts.qa_ai_review import summarize
    result = {"simple-01": dict(mode="mock", grams=90, latency_ms=50, unsafe=False,
                                restriction_violation=False, clarification_error=False)}
    report = summarize(cases(), result, mode="mock", model="test", prompt_version="fixture")
    group = report["categories"]["simple"]
    assert group["mean_absolute_percent_error"]["grams"] == 20
    assert group["skipped"] == 39 and group["unpriced"] == 1
    with pytest.raises(ValueError):
        summarize(cases(), result, mode="live", model="test", prompt_version="fixture")


def test_a_hold_fits_its_request():
    """A photo with a full prompt used to hold $0.60; $20 lasted 33 lost calls."""
    from lib import staging_ai
    photo = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 2_000_000}}
    request = {"messages": [{"role": "system", "content": "x" * 20_000},
                            {"role": "user", "content": [{"type": "text", "text": "суп"}, photo]}],  # noqa: i18n
               "max_completion_tokens": 6000}
    assert 50_000 < staging_ai.chat_bound(request) < 70_000
    # Never below what the provider can bill: a token is at least one byte.
    words = {"messages": [{"role": "user", "content": "ї" * 5000}], "max_completion_tokens": 1}  # noqa: i18n
    assert staging_ai.chat_bound(words) >= 10_000 * 40 // 100
    assert staging_ai.audio_bound(0) == 5000 and staging_ai.audio_bound(2 * 1024 * 1024) < 1_000_000
    for status, free in ((400, True), (429, True), (408, False), (500, False), (None, False)):
        exc = RuntimeError()
        exc.status_code = status
        assert staging_ai.refused(exc) is free
