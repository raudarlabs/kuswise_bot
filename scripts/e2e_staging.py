"""QA access, mock tiers, and isolation of test identities in a disposable DB."""
import hashlib
import hmac
import os
import time
import secrets
from unittest.mock import patch

import e2e_apple
import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app, qa_ready
from lib import billing, database, stage_qa, openai_client, privacy


def main():
    os.environ.update(VERCEL_ENV="preview", VERCEL_GIT_COMMIT_REF="staging",
                      VERCEL_BRANCH_URL=stage_qa.HOST, WEBHOOK_SECRET="x")
    os.environ["FEATURES"] = stage_qa.FEATURES
    conn = database.get_conn()
    database.init_db(conn)
    uid = e.UID
    base = m.serve(app)
    auth = "tma " + m.init_data(uid)

    def me():
        return a.call(base, auth, {"action": "me"})

    def command(seconds):
        stamp = str(int(time.time()) + seconds)
        proof = hmac.new(b"x", ("qa:join:" + stamp).encode(), hashlib.sha256).hexdigest()[:32]
        return "/start qa_" + stamp + "_" + proof

    assert conn.info.dbname.startswith("qa_")
    with patch.object(stage_qa, "verified_bot", return_value=True), patch.object(
            qa_ready, "STAGING_DB", conn.info.dbname):
        from lib import apple_login, app_auth
        from tests import apple_fake
        assert not stage_qa.has_test_settings(conn, uid)
        a.check("direct Telegram launch", me(), pred=lambda b: b["age_required"] and b["user"]["id"] == uid)
        a.check("bad Telegram session", a.call(base, "tma invalid", {"action": "me"}), 401)
        a.check("bad app session", a.call(base, "Bearer invalid", {"action": "me"}), 401)
        assert not stage_qa.admit(conn, {"message": {"from": {"id": uid},
                                                   "chat": {"type": "group", "id": -uid}}})
        invite = command(300)
        # An existing tester's previous menu diagnostics must remain scoped.
        fingerprint = hashlib.sha256(invite.rsplit("_", 1)[1].encode()).digest()
        conn.execute("INSERT INTO qa_access(user_id,invite) VALUES (%s,%s)", (uid, fingerprint))
        conn.commit()
        with patch("lib.telegram_helpers.set_chat_menu_button", return_value={"ok": True}) as set_menu:
            e.text(invite)
            assert set_menu.call_count == 1 and set_menu.call_args.args == (uid,)
        assert stage_qa.has_test_settings(conn, uid)
        a.check("first Mini App before age", me(), pred=lambda b: b["age_required"] and b["user"]["id"] == uid)
        a.check("unsigned launch", a.call(base, None, {"action": "me"}), 401)
        a.check("no diary before age", a.call(base, auth, {"action": "day"}), 403,
                pred=lambda b: b.get("error") == "age_required")
        stamp = invite.split("_")[1]
        status = dict.fromkeys(("db_verified", "bot_verified", "webhook", "outbound_locked", "qa_access",
                                "schema_current"), True)
        assert not qa_ready.enrollment(stamp, {})["checked"]
        with patch.object(stage_qa, "active", return_value=False):
            assert not qa_ready.enrollment(stamp, status)["checked"]
        assert not qa_ready.enrollment(str(int(stamp)+1), status)["enrolled"]
        from unittest.mock import MagicMock
        mock = MagicMock()
        mock.get.return_value.json.return_value = {"result": {"username": stage_qa.BOT, "id": 123}}
        mock.post.return_value.json.return_value = {"result": {"type": "web_app", "web_app": {
            "url": "https://" + stage_qa.HOST + "/app/?lang=uk"}}}
        with patch("httpx.Client") as client:
            client.return_value.__enter__.return_value = mock
            checked = qa_ready.enrollment(stamp, status)
        assert checked["enrolled"] and checked["private_menu_correct"] and checked["api_admission"]
        assert all(type(v) is bool for k, v in checked.items() if k != "public_bot_id")
        from lib import telegram_helpers
        with patch("httpx.Client") as client, patch.object(
                telegram_helpers, "set_chat_menu_button", return_value={"ok": True}) as set_menu:
            client.return_value.__enter__.return_value = mock
            wrong = MagicMock()
            wrong.json.return_value = {"result": {"type": "commands"}}
            good = mock.post.return_value
            mock.post.side_effect = [wrong, wrong, good, good]
            assert not qa_ready.enrollment(stamp, status)["private_menu_correct"]
            set_menu.assert_not_called()
            assert qa_ready.enrollment(stamp, status, sync=True)["private_menu_correct"]
            assert qa_ready.enrollment(stamp, status, sync=True)["private_menu_correct"]
            mock_locale = "uk" if (database.get_profile(conn, uid) or {}).get("lang") == "uk" else "en"
            set_menu.assert_called_once_with(uid, locale=mock_locale, timeout=4)
        print("ok scoped enrollment and private menu")
        other = uid + 1
        e.text("/start", uid=other)
        e.text(invite, uid=other)
        assert stage_qa.has_test_settings(conn, other)
        assert conn.execute("SELECT user_id FROM qa_access WHERE invite=%s", (fingerprint,)).fetchone() == (uid,)
        auth2 = "tma " + m.init_data(other)
        a.check("second account has its own identity",
                a.call(base, auth2, {"action": "me", "user_id": uid}),
                pred=lambda b: b["user"]["id"] == other and b["age_required"])
        # Sign in through the bot before onboarding, as in the iPhone app.
        verifier = secrets.token_urlsafe(48)
        sent = len(e.SENT)
        e.text("/start al_" + app_auth.challenge_of(verifier), uid=other)
        links = [button["url"] for entry in e.SENT[sent:]
                 for row in ((entry.get("payload") or {}).get("reply_markup") or {}).get("inline_keyboard", [])
                 for button in row if "/app-login?c=" in button.get("url", "")]
        assert len(links) == 1 and links[0].startswith("https://" + stage_qa.HOST + "/")
        request = {"action": "auth_exchange", "code": links[0].split("?c=")[1], "verifier": verifier}
        status, login = a.call(base, None, request)
        assert status == 200 and login.get("token")
        session = "Bearer " + login["token"]
        a.check("native Telegram session", a.call(base, session, {"action": "me"}),
                pred=lambda b: b["age_required"] and b["user"]["id"] == other)
        a.check("code is one-time", a.call(base, None, request), 401)
        a.check("second account sets age", a.call(base, auth2, {"action": "profile_set", "age": 26}))
        a.check("native sees own Telegram profile", a.call(base, session, {"action": "me"}),
                pred=lambda b: not b["age_required"] and b["user"]["id"] == other)
        # The staging list replaces Vercel's FEATURES: Apple Health must be in it.
        a.check("adult sees Apple Health", a.call(base, session, {"action": "me"}),
                pred=lambda b: b["features"]["apple_health"] is True)
        a.check("first account still separate", me(),
                pred=lambda b: b["age_required"] and b["features"]["apple_health"] is False)
        a.check("basic setup needs weight", a.call(base, session, {
            "action": "profile_set", "sex": "f", "goal": "maintain", "finish_basic_setup": True}))
        a.check("not complete without weight", a.call(base, session, {"action": "me"}),
                pred=lambda b: b["onboarding"])
        a.check("add actual weight", a.call(base, session, {"action": "weight_add", "kg": 64.5}))
        a.check("weigh-in alone cannot bypass height", a.call(base, session, {"action": "me"}),
                pred=lambda b: b["onboarding"])
        a.check("explicit basic finish", a.call(base, session, {
            "action": "profile_set", "goal": "maintain", "finish_basic_setup": True}),
            pred=lambda b: b["height_cm"] is None and b["weight_kg"] == 64.5)
        a.check("Mini App sees complete profile", a.call(base, auth2, {"action": "me"}),
                pred=lambda b: not b["onboarding"] and b["targets"]["kcal"] > 0)
        a.check("height can be added later", a.call(base, auth2, {"action": "profile_set", "height_cm": 170}),
                pred=lambda b: b["height_cm"] == 170)
        chosen = ["diary", "lose", "training"]
        a.check("three goals", a.call(base, session, {"action": "settings_set", "goals": chosen, "goal": "lose"}))
        for invalid in ([], None, "diary", [["lose"]], ["lose", "gain"], ["diary", "diary"],
                        ["unknown"], chosen + ["understand"]):
            a.check("invalid goals", a.call(base, session, {"action": "settings_set", "goals": invalid}), 400)
        a.check("conflicting primary", a.call(base, session, {"action": "settings_set",
                "goals": chosen, "goal": "diary"}), 400)
        a.check("Mini App sees all goals", a.call(base, auth2, {"action": "me"}),
                pred=lambda b: b["settings"]["goals"] == chosen and b["settings"]["goal"] == "lose")
        a.check("legacy choice", a.call(base, session, {"action": "settings_set", "goal": "diary"}),
                pred=lambda b: b["goals"] == ["diary"])
        with patch.object(apple_login, "apple_key", apple_fake.lookup):
            a.check("invalid Apple login", a.call(base, None, {"action": "auth_apple",
                    "identity_token": "invalid", "nonce": "x" * 32}), 401)
            for new in (True, False):
                status, login = e2e_apple.apple(base, "qa.example")
                assert status == 200 and login["created"] == new and login["token"]
                apple = "Bearer " + login["token"]
                profile = a.check("Apple-only sign in", a.call(base, apple, {"action": "me"}),
                                  pred=lambda b: b["user"]["apple"] and not b["user"]["telegram"]
                                  and b["age_required"] == new)
                if new:
                    apple_uid = profile["user"]["id"]
                    assert apple_uid not in (uid, other)
                    a.check("Apple age gate", a.call(base, apple, {"action": "profile_set", "age": 30}))
                else:
                    assert profile["user"]["id"] == apple_uid
        from lib import config, staging_ai, openai_voice
        from types import SimpleNamespace
        from concurrent.futures import ThreadPoolExecutor
        import json
        a.check("Premium without /start", a.call(base, apple, {"action": "me"}),
                pred=lambda b: b["premium"]["active"] and not b["premium"]["trial"])
        a.check("Premium by default", a.call(base, session, {"action": "me"}),
                pred=lambda b: b["premium"]["active"] and not b["premium"]["trial"])
        from datetime import datetime, timedelta, timezone
        from lib import push, routine, scheduler, stage_meals
        from unittest.mock import Mock
        device = "ExpoPushToken[DisposableTestPhone]"
        a.check("register staging iOS", a.call(base, session, {
            "action": "push_register", "token": device, "platform": "ios"}))
        push.register(conn, other, "ExpoPushToken[LoggedOutPhone]", "ios", login_hash="missing")
        assert push.tokens(conn, other) == [device]
        assert scheduler.wake_url() == stage_qa.MEAL_URL
        with patch.object(stage_meals, "DATABASE", conn.info.dbname), \
                patch.object(scheduler, "qstash_enabled", return_value=True), \
                patch.object(scheduler, "publish_wakeup", return_value=True) as publish, \
                patch.object(routine, "is_night", return_value=False), \
                patch("lib.telegram_helpers.send_message", return_value={"ok": True}) as tg_send, \
                patch("lib.telegram_helpers._http") as transport:
            transport.return_value.post.return_value.json.return_value = {"data": [{"status":"ok", "id":"test-ticket"}]}
            routine.save(conn, other, meals_on=True, meals=[{"time":"12:05", "type":"lunch"}])
            now = datetime.now(timezone.utc)
            args = {"expires_at":now + timedelta(minutes=5)}
            due = now - timedelta(seconds=1)
            water = scheduler.schedule(conn, routine.JOB_KIND, other, due, {"slot":"w:12:05"}, **args)
            assert not publish.called
            job = scheduler.schedule(conn, routine.JOB_KIND, other, due, {"slot":"m:12:05"}, **args)
            assert publish.call_count == 1
            assert stage_meals.tick(conn, water)["claimed"] == 0
            assert stage_meals.tick(conn, job)["done"] == 1
            assert stage_meals.tick(conn, job)["claimed"] == 0
            assert tg_send.call_count == 1 and tg_send.call_args.args[0] == other
            post = transport.return_value.post
            assert post.call_count == 1 and post.call_args.args[0] == push.SEND_URL
            assert [item["to"] for item in post.call_args.kwargs["json"]] == [device]
            assert sorted(conn.execute("SELECT channel,status FROM notify_log WHERE user_id=%s AND "
                                      "kind='meal_reminder'", (other,)).fetchall()) == [
                                      ("push", "pushed"), ("telegram", "sent")]
            assert not push.send(conn, other, "test", "test", {"kind":"other"}, 10, "other")
            assert post.call_count == 1
            routine.save(conn, other, meals_on=False)
            other_job = scheduler.schedule(conn, routine.JOB_KIND, other, due, {"slot":"m:13:05"}, **args)
            assert stage_meals.tick(conn, other_job)["done"] == 1
            assert post.call_count == tg_send.call_count == 1
            assert not push.tokens(conn, uid)
            assert not push.tokens(conn, apple_uid)
            fallback = Mock(return_value={"ok": True})
            assert stage_meals.deliver(conn, apple_uid, {}, "test", fallback)[0] == "dropped"
            fallback.assert_not_called()
        print("ok meal-only staging queue, private Telegram plus signed-in iOS, duplicate and opt-out")
        # Local DB and fake SDK responses only. Exercise real request construction and accounting.
        with patch.object(staging_ai, "DB", conn.info.dbname), patch.object(config, "OPENAI_MAX_RETRIES", 0), \
                patch.object(config, "OPENAI_API_KEY", "offline"), \
                patch.object(openai_client, "get_client") as sdk, patch.object(openai_voice, "get_client") as voice:
            fake = sdk.return_value.chat.completions.create
            fake.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="apple"))],
                                                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10))
            assert openai_client.chat_completion(model=config.OPENAI_MODEL_TEXT,
                messages=[{"role": "user", "content": "apple"}], max_output_tokens=10) == "apple"
            voice.return_value.audio.transcriptions.create.return_value = SimpleNamespace(
                text="a pear", usage=SimpleNamespace(seconds=4))
            assert openai_voice.transcribe_voice(b"test", locale="en") == "a pear"
            assert conn.execute("SELECT sum(settled) FROM qa_ai_calls").fetchone()[0] == 5053
            # A refused request costs nothing, a timeout keeps a hold of its own size.
            def ask_model(failure):
                fake.side_effect = failure
                try:
                    openai_client.chat_completion(model=config.OPENAI_MODEL_TEXT,
                        messages=[{"role": "user", "content": "apple"}], max_output_tokens=10)
                    raise AssertionError("failure point not reached")
                except type(failure):
                    fake.side_effect = None
            busy = RuntimeError("busy")
            busy.status_code = 429
            ask_model(busy)
            assert conn.execute("SELECT settled FROM qa_ai_calls ORDER BY id DESC LIMIT 1").fetchone()[0] == 0
            ask_model(TimeoutError("slow"))
            held, settled = conn.execute("SELECT held, settled FROM qa_ai_calls ORDER BY id DESC LIMIT 1").fetchone()
            assert settled is None and 53 < held < 5000, held
            conn.execute("DELETE FROM qa_ai_calls WHERE settled IS NULL")
            conn.commit()
            fake.reset_mock()
            fake()
            with patch.object(staging_ai, "LIMIT", 605053):
                def race(_):
                    try:
                        staging_ai.reserve("chat", 600000)
                        return 1
                    except staging_ai.Unavailable:
                        return 0
                with ThreadPoolExecutor(2) as pool:
                    assert sum(pool.map(race, [1, 2])) == 1
                try:
                    openai_client.chat_completion(model=config.OPENAI_MODEL_TEXT, messages=[], max_output_tokens=1)
                    raise AssertionError("budget bypass")
                except staging_ai.Unavailable:
                    assert fake.call_count == 1
        def food(note, **kw):
            data = {"is_food": True, "meal_name": note, "description": note, "health_notes": "",
                    "nutrition": {"calories": 90, "protein_g": 1, "carbs_g": 20, "fat_g": 1,
                                  "fiber_g": 2, "sugar_g": 3},
                    "ingredients": [{"name": note, "estimated_grams": 100, "estimated_calories": 90}],
                    "confidence": "medium", "meal_type": "snack"}
            return data, json.dumps(data)
        with patch("lib.handlers.diary.analyze_text", side_effect=food):
            meals = []
            for account, item in ((session, "one apple"), (apple, "one pear")):
                result = a.check("own food", a.call(base, account, {"action": "meal_add", "text": item}),
                                 pred=lambda b: b["meal"]["kcal"] == 90)
                meals.append(result["meal"]["id"])
            assert meals[0] != meals[1]
            for actor, own, foreign in [(auth2, *meals), (apple, *reversed(meals))]:
                a.check("my meal", a.call(base, actor, {"action": "meal_get", "id": own}))
                for action in ("meal_get", "meal_delete"):
                    a.check("private diary", a.call(base, actor, {"action": action, "id": foreign}), 404)
                today = a.call(base, actor, {"action": "me"})[1]["today"]
                a.check("only my diary", a.call(base, actor, {"action": "day", "date": today}),
                        pred=lambda b: [m["id"] for m in b["meals"]] == [own])
        from lib import wellbeing, notify
        with patch.object(stage_meals, "DATABASE", conn.info.dbname), \
                patch.object(scheduler, "qstash_enabled", return_value=True), \
                patch.object(scheduler, "publish_wakeup", return_value=True) as publish, \
                patch.object(wellbeing, "is_night", return_value=False), \
                patch.object(notify, "is_night", return_value=False), \
                patch("lib.telegram_helpers.send_message", return_value={"ok": True}) as tg_send, \
                patch("lib.telegram_helpers._http") as transport:
            post = transport.return_value.post
            post.return_value.json.return_value = {"data":[{"status":"ok", "id":"question-ticket"}]}
            privacy.grant_health_consent(conn, other)
            scheduler.cancel(conn, wellbeing.JOB_KIND, user_id=other)
            legacy = scheduler.schedule(conn, wellbeing.JOB_KIND, other, due, {"meal_ids": [meals[0]]},
                                        dedupe_key=f"wb:{other}", **args)
            assert stage_meals.tick(conn, legacy)["claimed"] == 0 and not publish.called
            wellbeing.plan_after_app_save(conn, other, meals[0])
            job = scheduler.pending(conn, other, wellbeing.JOB_KIND)[0]
            assert publish.called and job.payload["stage_followup"] and job.payload["meal_ids"] == [meals[0]]
            assert stage_meals.tick(conn, job.id)["claimed"] == 0
            conn.execute("UPDATE scheduled_jobs SET due_at=now() WHERE id=%s", (job.id,))
            conn.commit()
            assert stage_meals.tick(conn, job.id)["done"] == 1
            assert stage_meals.tick(conn, job.id)["claimed"] == 0
            assert post.call_count == tg_send.call_count == 1
            assert tg_send.call_args.args[0] == other and tg_send.call_args.kwargs["reply_markup"]["inline_keyboard"]
            msg = post.call_args.kwargs["json"][0]
            assert msg["to"] == device and msg["data"]["url"] == "/add/mood"
            assert msg["data"]["kind"] == "wellbeing"
            a.check("answer on iPhone", a.call(base, session, {"action":"wellbeing_add","symptom":"ok"}))
            assert conn.execute("SELECT answered_at IS NOT NULL FROM wellbeing_asks WHERE user_id=%s",
                                (other,)).fetchone() == (True,)
            wellbeing.set_delay(conn, other, 0)
            wellbeing.plan_after_app_save(conn, other, meals[0])
            assert not scheduler.pending(conn, other, wellbeing.JOB_KIND)
            assert post.call_count == tg_send.call_count == 1
            print("ok scheduled question on both channels, no backlog, no duplicates, app answer, opt-out")
        conn.execute("UPDATE qa_access SET valid_until=now()-interval '1 second' WHERE user_id=%s", (other,))
        conn.commit()
        a.check("expired settings do not block login", a.call(base, auth2, {"action": "me"}))
        e.text("/qa_free", uid=other)
        assert stage_qa.has_test_settings(conn, other)
        e.text("25")
        for mode, expected in [("free", False), ("premium", True), ("trial", True), ("free", False)]:
            e.text("/qa_" + mode)
            a.check(mode, me(), pred=lambda b: b["premium"]["active"] == expected
                    and b["premium"]["trial"] == (mode == "trial"))
        assert not billing.plan_offered(billing.PLAN_MONTH)
        assert not billing.tg_refund(uid, "none")["ok"]
        e.text("/qa_auto")
        a.check("back to Premium", me(), pred=lambda b: b["premium"]["active"])
        a.check("second tester still free", a.call(base, auth2, {"action":"me"}),
                pred=lambda b: not b["premium"]["active"])
        print("ok gated AI, isolated diaries and default Premium")
        privacy.delete_user_data(conn, uid)
        assert not stage_qa.has_test_settings(conn, uid)
        assert not database.get_profile(conn, uid)
        a.check("deleted profile starts fresh", me(), pred=lambda b: b["age_required"])
        a.check("second profile unaffected", a.call(base, auth2, {"action": "me"}),
                pred=lambda b: not b["age_required"] and b["user"]["id"] == other)
        assert not a.FAIL and not e.ERRORS
    conn.close()


if __name__ == "__main__":
    main()
