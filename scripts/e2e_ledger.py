"""Synthetic concurrency, crash recovery, grace, and API delivery tests."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import billing, database, quotas, quota_ledger as ledger
from lib.handlers import diary


def main():
    os.environ["FEATURES"] += ",quota_ledger=on"
    c = database.get_conn()
    database.init_db(c)
    base = m.serve(app)
    free, paid = e.UID, e.UID+1
    billing.grant_gift(c, paid, 7)

    def count(uid, bucket):
        return c.execute("SELECT coalesce(sum(count),0) FROM usage_quota WHERE user_id=%s AND action=%s",
                         (uid, bucket)).fetchone()[0]

    for uid, tier in [(free, "free"), (paid, "premium")]:
        assert quotas.tier_for(c, uid) == tier
        for i, result in enumerate(["error", "blur", "not_food", "error", "not_food"]):
            token = ledger.begin("tg" if i % 2 else "meal_add", str(i))
            assert quotas.consume(c, uid, "meal_photo").allowed
            ledger.settle(c, result)
            ledger.finish(c, token)
            assert count(uid, "meal_photo") == int(i == 4)
            assert ledger.grace_left(c, uid) == [2, 1, 0, 0, 0][i]
        print("ok", tier, "grace and repeated settlement")
    token = ledger.begin("meal_add", "voice")
    assert quotas.consume(c, free, "voice_transcribe").allowed
    assert quotas.consume(c, free, "meal_analysis").allowed
    ledger.finish(c, token, True)
    assert count(free, "voice_transcribe") == 1 and count(free, "meal_analysis") == 0
    print("ok one voice chain")
    # A spoken question is a question: it moves to that limit and stops there.
    uid = free+30
    asked = []
    for i in range(4):
        token = ledger.begin("tg", f"spoken{i}")
        assert ledger.reserve(c, uid, "voice_transcribe", 30)[0] == "ok"
        reason = ledger.reserve(c, uid, "ask", 2)[0]
        asked.append(reason)
        ledger.settle(c, "success" if i else "error")  # the first answer failed: given back
        ledger.finish(c, token)
    assert asked == ["ok", "ok", "ok", "over"], asked
    assert count(uid, "ask") == 2 and count(uid, "voice_transcribe") == 1
    c.commit()
    print("ok spoken questions")
    # Not about food: five free messages a day, then each paid call counts.
    uid = free+20
    for i in range(8):
        for bucket, channel in (("meal_analysis", "meal_add"), ("draft_fix", "tg")):
            token = ledger.begin(channel, f"{bucket}{i}")
            assert ledger.reserve(c, uid, bucket, 50)[0] == "ok"
            assert ledger.settle(c, "not_food" if bucket == "meal_analysis" else "not_understood") is None
            ledger.finish(c, token)
        c.execute("UPDATE quota_operations SET created_at=now()-interval '2 minutes' WHERE user_id=%s", (uid,))
        c.commit()
    assert count(uid, "meal_analysis") + count(uid, "draft_fix") == 16 - ledger.TEXT_GRACE
    assert ledger.grace_left(c, uid) == 2  # photos keep their own
    c.commit()
    print("ok text that is not food")

    def race(uid, same):
        barrier = Barrier(2)
        def attempt(key):
            with database.get_conn() as db:
                token = ledger.begin("meal_add", "shared" if same else key)
                barrier.wait(timeout=5)
                reason, _ = ledger.reserve(db, uid, "meal_photo", 1)
                ledger.finish(db, token, True)
                return reason
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, ["a", "b"]))
        assert set(results) == {"ok", "duplicate" if same else "over"}
        assert count(uid, "meal_photo") == 1
    race(free+2, False)
    race(free+3, True)
    print("ok concurrent last attempt and duplicate")

    uid = free+4
    token = ledger.begin("meal_add", "crash")
    assert ledger.reserve(c, uid, "meal_photo", 1)[0] == "ok"
    ledger.finish(None, token)
    c.execute("UPDATE quota_operations SET created_at=now()-interval '20 minutes' WHERE user_id=%s", (uid,))
    c.commit()
    assert ledger.recover(c) == 1 and ledger.recover(c) == 0
    assert count(uid, "meal_photo") == 0
    with patch.object(database, "_today_str", return_value="2028-02-29"):
        assert ledger.grace_left(c, paid) == 2
    print("ok midnight and interrupted reservation")

    uid = free+5
    e.text("/start", uid=uid)
    auth = "tma " + m.init_data(uid)
    def photo(op):
        return a.call(base, auth, {"action": "meal_add", "photo": "/9j/AA==", "operation_id": op})
    with patch.object(diary, "analyse_meal", return_value=(None, "", "diary_e.not_food")):
        for n in range(3):
            a.check("not food", photo(str(n)), 422, pred=lambda b: b["photo_grace_left"] == max(0,1-n))
        a.check("same request", photo("2"), 409)
    assert count(uid, "meal_photo") == 1
    with patch.object(diary, "analyse_meal", return_value=(None, "", "errors.photo_analysis_failed")):
        a.check("technical error", photo("tech"), 502)
    assert count(uid, "meal_photo") == 1
    # «Try again» after a failure sends the same operation (app build 39 too).
    broken = {"action": "meal_add", "text": "omelette", "operation_id": "again"}
    with patch.object(diary, "analyse_meal", return_value=(None, "", "errors.photo_analysis_failed")):
        a.check("first attempt fails", a.call(base, auth, broken), 502)
        a.check("second attempt runs and fails too", a.call(base, auth, broken), 502)
    assert count(uid, "meal_analysis") == 0
    rows = c.execute("SELECT count(*) FROM quota_operations WHERE user_id=%s AND operation LIKE 'meal_add:again%%'",
                     (uid,)).fetchone()[0]
    c.commit()
    assert rows == 2  # every attempt still counts towards the per-minute limit
    before = c.execute("SELECT count(*) FROM meals WHERE user_id=%s", (uid,)).fetchone()[0]
    a.check("third attempt works", a.call(base, auth, broken))
    a.check("and is never repeated", a.call(base, auth, broken), 409)
    assert c.execute("SELECT count(*) FROM meals WHERE user_id=%s", (uid,)).fetchone()[0] == before + 1
    assert count(uid, "meal_analysis") == 1
    c.commit()
    add = {"action":"meal_add", "text":"borscht", "operation_id":"delivery"}
    a.check("first delivery", a.call(base, auth, add))
    a.check("lost response, redelivery", a.call(base, auth, add), 409)
    assert count(uid, "meal_analysis") == 2
    uid = free+6
    auth = "tma " + m.init_data(uid)
    e.text("/start", uid=uid)
    empty = dict.fromkeys(("calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g"), 0)
    with patch.object(diary, "analyze_photo", return_value=({"recognition_status": "blur",
                                                            "nutrition": empty, "ingredients": []}, "")):
        a.check("blur", photo("blurry"), 422,
                pred=lambda b: b["error"] == "blur" and b["photo_grace_left"] == 1)
    with patch.object(diary, "analyse_meal", return_value=(None, "", "diary_e.not_food")):
        e.photo(uid=uid)
    assert ledger.grace_left(c, uid) == 0 and count(uid, "meal_photo") == 0
    a.check("chat and API share grace", a.call(base, auth, {"action":"me"}),
            pred=lambda b: b["photo_grace_left"] == 0)
    with patch.object(diary, "analyze_photo", return_value=({"recognition_status": "blur"}, "")):
        a.check("malformed model response", photo("malformed"), 502)
    assert count(uid, "meal_photo") == 0
    with patch.object(diary, "upsert_daily_log_from_meal", side_effect=RuntimeError("QA save interrupted")):
        a.check("failed persistence", a.call(base, auth, dict(add, operation_id="lost")), 500)
    assert count(uid, "meal_analysis") == 0
    assert not c.execute("SELECT id FROM meals WHERE user_id=%s", (uid,)).fetchone()
    assert not a.FAIL
    assert [item["event"] for item in e.ERRORS] == ["analysis_rejected", "app_api_failed"]
    from types import SimpleNamespace
    from lib.handlers import ask, plan
    uid = free + 7
    e.text("/start", uid=uid)
    profile = database.get_profile(c, uid) or {}
    for successful in (False, True):
        def run(key, fn):
            token = ledger.begin("tg", key + str(int(successful)))
            try:
                fn()
            finally:
                ledger.finish(c, token)
            assert count(uid, key) == int(successful)
        with patch.object(ask, "_memory_answer", return_value=ask.AskAnswer("Test", tools=SimpleNamespace(proposals=[], locked_rows=0)) if successful else None):
            run("ask", lambda: ask.handle_ask_memory(c, uid, uid, "recipe", profile))
        with patch.object(plan, "suggest_text", return_value="Soup" if successful else None):
            run("suggest", lambda: plan._run_suggest_meal(c, uid, uid, profile))
        with patch.object(plan, "_k_generate_plan", return_value={"days": []}), \
                patch.object(plan, "save_meal_plan", return_value=7,
                             side_effect=None if successful else TimeoutError()), patch.object(plan, "_send_plan_day"):
            run("plan_generate", lambda: plan._build_and_send_plan(c, uid, uid, profile, ""))
    print("ok chat recipe and plan refunds and successful retries")
    c.close()


if __name__ == "__main__":
    main()
