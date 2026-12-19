"""The notification gate (lib/notify.py) and app push (lib/push.py) on a
throwaway local Postgres. Telegram and Expo are faked; SQL is real.

NEVER point it at a real database (see scripts/e2e_smoke.py).
Usage: .venv/bin/python scripts/e2e_notify.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e2e_miniapp as m  # noqa: E402  (imports e2e_smoke: env, fake Telegram/OpenAI)
import e2e_smoke as e  # noqa: E402
import httpx  # noqa: E402

FAIL: list[str] = []
PUSHES: list[dict] = []
EXPO = {"ticket": {"status": "ok", "id": "t1"}, "receipt": {}}
_tg_post = httpx.Client.post


def _post(self, url, *a, **kw):
    url = str(url)
    if "exp.host" in url and url.endswith("/push/send"):
        msgs = kw.get("json") or []
        PUSHES.extend(msgs)
        return e._Resp({"data": [dict(EXPO["ticket"]) for _ in msgs]})
    if "exp.host" in url and url.endswith("/getReceipts"):
        ids = (kw.get("json") or {}).get("ids") or []
        return e._Resp({"data": {i: EXPO["receipt"] for i in ids}})
    return _tg_post(self, url, *a, **kw)


httpx.Client.post = _post

TOKEN = "ExponentPushToken[abcdefghijklmnop1234]"


def check(label: str, ok: bool, info="") -> None:
    if not ok:
        FAIL.append(label)
    print(f"{'ok ' if ok else 'BAD'} {label}: {str(info)[:150]}")


def sql(conn, q: str, args=()):
    with conn.cursor() as cur:
        cur.execute(q, args)
        rows = cur.fetchall() if cur.description else None
    conn.commit()
    return rows


def flag(on: bool) -> None:
    feats = [f for f in os.environ["FEATURES"].split(",") if not f.startswith("notify_hub=")]
    os.environ["FEATURES"] = ",".join(feats + [f"notify_hub={'on' if on else 'off'}"])


def quiet(conn, uid: int) -> None:
    """Not active for 20 minutes, no unanswered messages."""
    sql(conn, "INSERT INTO notify_state (user_id, last_active_at, unanswered) "
              "VALUES (%s, now() - INTERVAL '20 minutes', 0) ON CONFLICT (user_id) DO UPDATE "
              "SET last_active_at = now() - INTERVAL '20 minutes', unanswered = 0", (uid,))


def tg_sent(n: int) -> list[str]:
    return [s["payload"].get("text") or "" for s in e.SENT[n:] if s["method"] == "sendMessage"]


def main():
    from lib import app_auth, notify, push
    from lib.database import get_conn, init_db
    conn = get_conn()
    init_db(conn)
    e.text("/start")
    e.text("борщ з хлібом")  # noqa: i18n
    for data, mid in e.buttons_since(0)[:8]:
        if "purp" in data or "skip" in data:
            e.press(data, mid)
    uid = e.UID
    # Daytime for the user wherever the test runs.
    notify._local = lambda c, u, p: datetime(2026, 12, 19, 13, 0)

    # 1. Flag off: the caller's own send, nothing logged.
    flag(False)
    called = []
    st, _ = notify.send(conn, uid, "idea", telegram=lambda: called.append(1) or {"ok": True})
    rows = sql(conn, "SELECT count(*) FROM notify_log")[0][0]
    check("flag off: plain send, no log", st == "sent" and called == [1] and rows == 0, (st, rows))
    flag(True)

    # 2. Active in the last 10 minutes: only service gets through.
    e.text("/today")
    d = notify.decide(conn, uid, "idea")
    check("active user: idea waits", not d.allow and d.reason == "active", d.reason)
    check("active user: service goes", notify.decide(conn, uid, "billing").allow)
    check("deliver says later while active", notify.deliver(conn, uid, "idea", "x") == "later")

    # 3. Daily cap and groups.
    sql(conn, "DELETE FROM notify_log")
    outs = []
    for _ in range(4):
        quiet(conn, uid)
        outs.append(notify.deliver(conn, uid, "meal_reminder", "Час поїсти"))  # noqa: i18n
    check("reminders: 3 then the summary's slot is kept", outs == ["sent"] * 3 + ["dropped"], outs)
    quiet(conn, uid)
    check("evening summary still fits", notify.deliver(conn, uid, "day_summary", "Підсумок") == "sent")  # noqa: i18n
    quiet(conn, uid)
    check("fifth message: over the cap", notify.deliver(conn, uid, "idea", "i") == "dropped")
    reasons = [r[0] for r in sql(conn, "SELECT reason FROM notify_log WHERE status = 'dropped' ORDER BY id")]
    check("drop reasons logged", reasons == ["daily_cap", "daily_cap"], reasons)

    sql(conn, "DELETE FROM notify_log")
    quiet(conn, uid)
    notify.deliver(conn, uid, "weight_checkin", "w")
    quiet(conn, uid)
    check("weekly check-in leaves the evening summary", notify.deliver(conn, uid, "day_summary", "s") == "sent")
    quiet(conn, uid)
    check("nudge after the summary: same group", notify.deliver(conn, uid, "day_nudge", "n") == "dropped")
    quiet(conn, uid)
    check("one idea a day", notify.deliver(conn, uid, "idea", "i") == "sent"
          and (quiet(conn, uid) or notify.deliver(conn, uid, "idea", "i2") == "dropped"))

    sql(conn, "DELETE FROM notify_log")
    for day in range(3):
        sql(conn, "INSERT INTO notify_log (user_id, kind, category, channel, status, local_date, created_at) "
                  "VALUES (%s, 'morning', 'ideas', 'telegram', 'sent', '2026-12-1' || %s, now() - make_interval(days => %s))",
            (uid, str(day), day + 1))
    quiet(conn, uid)
    d = notify.decide(conn, uid, "morning")
    check("morning: at most 3 a week", not d.allow and d.reason == "morning_week", d.reason)

    # 4. Night.
    notify._local = lambda c, u, p: datetime(2026, 12, 19, 23, 45)
    sql(conn, "DELETE FROM notify_log")
    quiet(conn, uid)
    check("night: reminders wait", notify.decide(conn, uid, "meal_reminder").reason == "night")
    check("night: service goes", notify.decide(conn, uid, "billing").allow)
    notify._local = lambda c, u, p: datetime(2026, 12, 19, 13, 0)

    # 5. Three without a reaction -> pause, said once; activity lifts it.
    sql(conn, "UPDATE notify_state SET unanswered = 3, paused_notice_at = NULL, "
              "last_active_at = now() - INTERVAL '1 hour' WHERE user_id = %s", (uid,))
    n = len(e.SENT)
    r1 = notify.deliver(conn, uid, "idea", "i")
    r2 = notify.deliver(conn, uid, "idea", "i")
    notices = [t for t in tg_sent(n) if "🔕" in t]
    check("paused: dropped, notice once", r1 == r2 == "dropped" and len(notices) == 1, notices)
    e.text("/today")
    st = sql(conn, "SELECT unanswered, paused_notice_at FROM notify_state WHERE user_id = %s", (uid,))[0]
    check("writing to the bot lifts the pause", st[0] == 0 and st[1] is None, st)

    # 6. Switches.
    sql(conn, "DELETE FROM notify_log")
    notify.set_prefs(conn, uid, {"ideas": False})
    quiet(conn, uid)
    check("ideas off -> dropped", notify.decide(conn, uid, "idea").reason == "switched_off")
    notify.set_prefs(conn, uid, {"ideas": True})
    check("offers on in Telegram by default", notify.decide(conn, uid, "offer").allow)

    # 7. Push: one channel, payload, opened.
    push.register(conn, uid, TOKEN, "ios", "iPhone", login_hash="h1")
    check("offers off by default on push", notify.decide(conn, uid, "offer").reason == "switched_off")
    n, p = len(e.SENT), len(PUSHES)
    out = notify.deliver(conn, uid, "meal_reminder", "<b>Час</b> поїсти")  # noqa: i18n
    msg = PUSHES[p] if len(PUSHES) > p else {}
    check("pushed, not sent to the chat", out == "pushed" and not tg_sent(n), out)
    check("push payload", msg.get("to") == TOKEN and msg.get("ttl") == 4500
          and msg.get("data", {}).get("url") == "/add" and msg.get("data", {}).get("kind") == "meal_reminder"
          and msg.get("body") == "Час поїсти" and msg.get("title"), msg)  # noqa: i18n
    lid = msg.get("data", {}).get("id")
    sql(conn, "UPDATE notify_state SET unanswered = 2 WHERE user_id = %s", (uid,))
    check("opened", notify.opened(conn, uid, lid))
    st = sql(conn, "SELECT opened_at IS NOT NULL FROM notify_log WHERE id = %s", (int(lid),))[0][0]
    un = sql(conn, "SELECT unanswered FROM notify_state WHERE user_id = %s", (uid,))[0][0]
    check("opened stamps the log, resets silence", st and un == 0, (st, un))
    check("someone else's id is ignored", not notify.opened(conn, uid + 1, lid))

    quiet(conn, uid)
    n, p = len(e.SENT), len(PUSHES)
    long = "Сьогодні ти добре впорався з білком. Завтра додай овочів до обіду. " * 3  # noqa: i18n
    out = notify.deliver(conn, uid, "day_summary", long, push_body=notify.first_sentence(long))
    check("summary push carries the first sentence",
          out == "pushed" and PUSHES[p]["body"] == "Сьогодні ти добре впорався з білком.", PUSHES[p:])  # noqa: i18n

    sql(conn, "DELETE FROM notify_log")
    quiet(conn, uid)
    n = len(e.SENT)
    st, resp = notify.send(conn, uid, "wellbeing", push_ok=False, telegram=lambda: {"ok": True})
    check("push_ok=False stays in Telegram", st == "sent", st)

    # The wellbeing question is a follow-up the person chose: it comes while
    # they are active, with "ideas" off and a full day, and goes as a push.
    sql(conn, "DELETE FROM notify_log")
    notify.touch_active(conn, uid)
    notify.set_prefs(conn, uid, {"ideas": False})
    check("wellbeing while active, ideas off -> allowed",
          notify.decide(conn, uid, "wellbeing").allow, notify.decide(conn, uid, "wellbeing"))
    p = len(PUSHES)
    st, resp = notify.send(conn, uid, "wellbeing", push_body="Як ти почуваєшся? борщ",  # noqa: i18n
                           telegram=lambda: {"ok": True})
    check("wellbeing -> push to /add/mood", st == "pushed" and PUSHES[p]["data"]["url"] == "/add/mood",
          PUSHES[p:])
    check("wellbeing takes no daily room", notify._counts(conn, uid, notify._local(conn, uid, None)
                                                         .date().isoformat())[0] == 0)
    notify.set_prefs(conn, uid, {"ideas": True})

    # Expo says the device is gone: removed, Telegram instead.
    EXPO["ticket"] = {"status": "error", "details": {"error": "DeviceNotRegistered"}}
    sql(conn, "DELETE FROM notify_log")
    quiet(conn, uid)
    n = len(e.SENT)
    out = notify.deliver(conn, uid, "water_reminder", "Вода")  # noqa: i18n
    check("dead device -> removed, Telegram", out == "sent" and not push.has_device(conn, uid)
          and "Вода" in tg_sent(n), out)  # noqa: i18n
    EXPO["ticket"] = {"status": "ok", "id": "t2"}

    # Receipts.
    push.register(conn, uid, TOKEN, "ios", "", login_hash="h1")
    sql(conn, "INSERT INTO push_tickets (ticket_id, token, user_id, created_at) "
              "VALUES ('old1', %s, %s, now() - INTERVAL '20 minutes')", (TOKEN, uid))
    EXPO["receipt"] = {"status": "error", "details": {"error": "DeviceNotRegistered"}}
    got = push.check_receipts(conn)
    check("receipt DeviceNotRegistered removes the device",
          got.get("removed") == 1 and not push.has_device(conn, uid), got)
    EXPO["receipt"] = {"status": "ok"}

    # 8. The app API.
    from api import app as app_http
    base = m.serve(app_http)
    verifier = "v" * 43
    code = app_auth.start_login(conn, uid, app_auth.challenge_of(verifier))
    _, token, _ = app_auth.exchange(conn, code, verifier, "iPhone 17")
    bearer = "Bearer " + token
    tma = "tma " + m.init_data(uid)

    def call(auth, payload):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(base + "/", data=json.dumps(payload).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", auth)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"{}")

    check("push_register (Bearer)", call(bearer, {"action": "push_register", "token": TOKEN,
                                                   "platform": "ios", "device": "iPhone"}) == (200, {"ok": True}))
    check("push_register again (idempotent)", call(bearer, {"action": "push_register", "token": TOKEN,
                                                             "platform": "ios"})[0] == 200)
    check("push_register bad token -> 400", call(bearer, {"action": "push_register", "token": "x",
                                                           "platform": "ios"})[0] == 400)
    check("push_register from the Mini App -> 400", call(tma, {"action": "push_register", "token": TOKEN,
                                                                "platform": "ios"})[0] == 400)
    code_, body = call(bearer, {"action": "routine_get"})
    check("routine_get: notify + push", code_ == 200 and body.get("push") is True
          and body.get("notify") == {"summaries": True, "ideas": True, "offers": False}, body)
    code_, body = call(bearer, {"action": "routine_set", "notify": {"offers": True}})
    check("routine_set notify.offers", code_ == 200 and body["notify"]["offers"] is True, body)
    code_, body = call(bearer, {"action": "routine_set", "daily_messages": False})
    check("daily_messages=false sets summaries and ideas",
          code_ == 200 and body["notify"]["summaries"] is False and body["notify"]["ideas"] is False
          and body["daily_messages"] is False, body)
    call(bearer, {"action": "routine_set", "daily_messages": True})
    check("routine_set bad notify -> 400", call(bearer, {"action": "routine_set",
                                                          "notify": {"reminders": True}})[0] == 400)
    check("notify_opened", call(bearer, {"action": "notify_opened", "id": "999999"}) == (200, {"ok": True}))
    code_, body = call(bearer, {"action": "day"})
    check("day has summary", code_ == 200 and "summary" in body, list(body))
    check("push_unregister", call(bearer, {"action": "push_unregister", "token": TOKEN}) == (200, {"ok": True})
          and not push.has_device(conn, uid))
    call(bearer, {"action": "push_register", "token": TOKEN, "platform": "ios"})
    check("logout removes the device", call(bearer, {"action": "auth_logout"})[0] == 200
          and not push.has_device(conn, uid))

    flag(False)
    code_, body = call(tma, {"action": "routine_get"})
    check("flag off: no notify in routine_get", code_ == 200 and "notify" not in body, body)
    check("flag off: routine_set notify -> 403", call(tma, {"action": "routine_set",
                                                             "notify": {"ideas": True}})[0] == 403)
    flag(True)

    st = notify.stats(conn, 7)
    check("stats per kind", isinstance(st, list) and all("kind" in r for r in st), st[:2])
    conn.close()

    errs = [x for x in e.ERRORS]
    print("backend errors:", len(errs))
    for x in errs[:5]:
        print("  ", x.get("event"), str(x.get("fields"))[:200])
    print("FAILED:", ", ".join(FAIL) or "none")
    sys.exit(1 if FAIL or errs else 0)


if __name__ == "__main__":
    os.environ["DATABASE_URL"] = sys.argv[1]
    main()
