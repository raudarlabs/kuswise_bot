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
        a.check("first account still separate", me(), pred=lambda b: b["age_required"])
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
        assert "QA sample" in openai_client.chat_completion(model="mock", messages=[], max_output_tokens=10)
        print("ok payments disabled and AI sample")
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
