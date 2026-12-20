"""QA access, mock tiers, and isolation of test identities in a disposable DB."""
import hashlib
import hmac
import os
import time
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app, qa_ready
from lib import billing, database, stage_qa, openai_client, privacy


def main():
    os.environ.update(VERCEL_ENV="preview", VERCEL_GIT_COMMIT_REF="staging",
                      VERCEL_BRANCH_URL=stage_qa.HOST, WEBHOOK_SECRET="x")
    os.environ["FEATURES"] += ",age_check=on,quota_ledger=on,teen_mode=on"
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
        a.check("private staging", me(), 403)
        e.text("/qa_premium")
        e.text(command(-10))
        assert not stage_qa.member(conn, uid)
        invite = command(300)
        with patch("lib.telegram_helpers.set_chat_menu_button", return_value={"ok": True}) as set_menu:
            e.text(invite)
            assert set_menu.call_count == 1 and set_menu.call_args.args == (uid,)
        assert stage_qa.member(conn, uid)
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
        e.text(invite, uid=uid + 1)
        assert not stage_qa.member(conn, uid + 1)
        print("ok expired and reused invites refused")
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
        assert not stage_qa.member(conn, uid)
        a.check("membership removed", me(), 403)
        assert not a.FAIL and not e.ERRORS
    conn.close()


if __name__ == "__main__":
    main()
