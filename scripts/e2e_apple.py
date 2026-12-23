"""Sign in with Apple on a throwaway local Postgres (see scripts/e2e_smoke.py).
Never run against Neon. Apple's keys are faked with tests/apple_fake.py.

Covers: a new Apple-only account and its app onboarding, logging a meal,
nothing sent to Telegram for it, signing in again, an Apple ID on a
Telegram account (link, sign in with it, conflict, unlink), joining an
Apple-only account to a new Telegram user (/start ak_…) and to one with
meals (conflict, then keep), and deletion.
Usage: .venv/bin/python scripts/e2e_apple.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import hashlib
import base64
import os
import re
import secrets
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import e2e_app_api as a  # noqa: E402
import e2e_miniapp as m  # noqa: E402
import e2e_smoke as e  # noqa: E402

call, check, FAIL = a.call, a.check, a.FAIL
NEW_TG = 777555


def apple(base: str, sub: str, **extra) -> tuple[int, dict]:
    from tests import apple_fake
    nonce = secrets.token_hex(32)
    body = {"action": "auth_apple", "identity_token": apple_fake.token(sub, nonce), "nonce": nonce,
            "device": "iPhone test", **extra}
    return call(base, None, body)


def bearer(tok: str) -> str:
    return "Bearer " + tok


def link_code(uid: int) -> tuple[str, str]:
    """(code, verifier) from the bot's /start ak_ button for Telegram ``uid``."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    n = len(e.SENT)
    e.text(f"/start ak_{challenge}", uid=uid)
    for x in e.SENT[n:]:
        for row in ((x.get("payload") or {}).get("reply_markup") or {}).get("inline_keyboard") or []:
            for b in row:
                mm = re.search(r"/app-login\?c=([A-Za-z0-9_-]+)", b.get("url") or "")
                if mm:
                    return mm.group(1), verifier
    return "", verifier


def main():
    from api import app as app_http
    from lib import apple_login, cohorts
    from lib.database import get_conn, init_db
    from lib.identity import is_app_only
    from tests import apple_fake
    apple_login.apple_key = apple_fake.lookup          # Apple's JWKS, faked
    conn = get_conn()
    init_db(conn)
    e.text("/start")
    for meal in ("омлет з двох яєць", "борщ з хлібом"):  # noqa: i18n
        e.text(meal)
        for data, mid in e.buttons_since(0)[:8]:
            if "purp" in data or "skip" in data:
                e.press(data, mid)
    base = m.serve(app_http)
    tma = "tma " + m.init_data(e.UID)
    sent0 = len(e.SENT)

    # ---- a new Apple-only account
    check("bad token -> 401", call(base, None, {"action": "auth_apple", "identity_token": "x.y.z",
                                                "nonce": "n" * 32}), 401)
    one = check("auth_apple creates", apple(base, "sub.one", first_name="Оля"),  # noqa: i18n
                pred=lambda b: b["created"] is True and b["token"])
    t1 = bearer(one.get("token", ""))
    me = check("me: app-only, onboarding", call(base, t1, {"action": "me"}),
               pred=lambda b: b["user"]["telegram"] is False and b["user"]["apple"] is True
               and b["onboarding"] is True and b["user"]["first_name"] == "Оля")  # noqa: i18n
    app_uid = (me.get("user") or {}).get("id", 0)
    check("app-only id is synthetic", (200, {"id": app_uid}), pred=lambda _: is_app_only(app_uid))
    check("profile_set goal bad -> 400", call(base, t1, {"action": "profile_set", "goal": "fly"}), 400)
    check("weight_add first (as the app does)", call(base, t1, {"action": "weight_add", "kg": 72.5}))
    check("still onboarding", call(base, t1, {"action": "me"}), pred=lambda b: b["onboarding"])
    check("profile_set without goal: lose from the target",
          call(base, t1, {"action": "profile_set", "sex": "f", "age": 31, "height_cm": 168,
                          "target_weight_kg": 65, "weekly_delta_kg": -0.5}),
          pred=lambda b: b["target_weight_kg"] == 65 and b["weekly_delta_kg"] == -0.5)
    check("onboarding done, norm computed", call(base, t1, {"action": "me"}),
          pred=lambda b: b["onboarding"] is False and 1100 < b["targets"]["kcal"] < 2000)
    kp = check("keep account", apple(base, "sub.keep"), pred=lambda b: b["created"])
    tk = bearer(kp.get("token", ""))
    call(base, tk, {"action": "weight_add", "kg": 80})
    check("target within 1 kg -> keep, done",
          call(base, tk, {"action": "profile_set", "sex": "m", "age": 40, "height_cm": 180, "target_weight_kg": 80.5}))
    check("keep: onboarding done", call(base, tk, {"action": "me"}), pred=lambda b: b["onboarding"] is False)
    gn = check("gain account", apple(base, "sub.gain"), pred=lambda b: b["created"])
    tg_ = bearer(gn.get("token", ""))
    call(base, tg_, {"action": "profile_set", "sex": "f", "age": 22, "height_cm": 160, "target_weight_kg": 55})
    check("target before weight: still onboarding", call(base, tg_, {"action": "me"}), pred=lambda b: b["onboarding"])
    call(base, tg_, {"action": "weight_add", "kg": 50})
    check("weight after target: gain, done", call(base, tg_, {"action": "me"}),
          pred=lambda b: b["onboarding"] is False)
    check("meal_add", call(base, t1, {"action": "meal_add", "text": "омлет з двох яєць"}),  # noqa: i18n
          pred=lambda b: b["meal"]["kcal"] > 0)
    check("nothing sent to Telegram for it", (200, {}),
          pred=lambda _: not any(is_app_only((x.get("payload") or {}).get("chat_id")) for x in e.SENT[sent0:]))
    again = check("auth_apple again: same account", apple(base, "sub.one"), pred=lambda b: b["created"] is False)
    check("same user", call(base, bearer(again.get("token", "")), {"action": "me"}),
          pred=lambda b: b["user"]["id"] == app_uid)
    who = [u for u in cohorts.nudge_cohort(conn, window=(0, 24))]
    check("no cron cohort without a push device", (200, {}),
          pred=lambda _: all(u["user_id"] != app_uid for u in who))

    # ---- an Apple ID on a Telegram account
    from tests import apple_fake as af
    nonce = secrets.token_hex(32)
    from lib import apple_login, billing
    unused = apple_login.create_app_only(conn, {"sub": "sub.tg"}, "", "en", None)
    billing.grant_gift(conn, unused, 3, note="unused-diary")
    check("link Apple to Telegram", call(base, tma, {"action": "auth_apple_link", "nonce": nonce,
                                                     "identity_token": af.token("sub.tg", nonce)}))
    assert not billing.premium_status(conn, unused)["active"]
    assert conn.execute("SELECT 1 FROM billing_grants WHERE user_id=%s AND note='unused-diary'",
                        (e.UID,)).fetchone()
    check("me: telegram + apple", call(base, tma, {"action": "me"}),
          pred=lambda b: b["user"]["telegram"] is True and b["user"]["apple"] is True and b["onboarding"] is False)
    n_before = len(e.SENT)
    viaapple = check("sign in with that Apple ID", apple(base, "sub.tg"), pred=lambda b: b["created"] is False)
    check("…is the Telegram account", call(base, bearer(viaapple.get("token", "")), {"action": "me"}),
          pred=lambda b: b["user"]["id"] == e.UID)
    check("…and the chat got the sign-in notice", (200, {}),
          pred=lambda _: any((x.get("payload") or {}).get("chat_id") == e.UID for x in e.SENT[n_before:]))
    nonce = secrets.token_hex(32)
    check("link an Apple ID that has its own diary -> 409",
          call(base, tma, {"action": "auth_apple_link", "nonce": nonce, "identity_token": af.token("sub.one", nonce)}),
          409, pred=lambda b: b.get("message") and b["can_merge"] and b["apple"]["meals"] == 1)
    check("unlink refused for app-only", call(base, t1, {"action": "auth_apple_unlink"}), 400)

    # ---- an Apple-only account joins a brand-new Telegram user
    code, ver = link_code(NEW_TG)
    check("bot gives a join button to a new user", (200, {"code": code}), pred=lambda _: bool(code))
    check("a join code is not a login code", call(base, None, {"action": "auth_exchange", "code": code,
                                                               "verifier": ver}), 401)
    check("bad join code -> 400 with message, not 401",
          call(base, t1, {"action": "auth_telegram_link", "code": code, "verifier": ver}), 400,
          pred=lambda b: b.get("message"))
    check("token still alive after a bad code", call(base, t1, {"action": "me"}))
    code, ver = link_code(NEW_TG)
    j = check("auth_telegram_link moves the diary", call(base, t1, {"action": "auth_telegram_link",
                                                                    "code": code, "verifier": ver}),
              pred=lambda b: b["joined"] == "moved" and b["token"])
    check("old token dead", call(base, t1, {"action": "me"}), 401)
    t_new = bearer(j.get("token", ""))
    check("now the Telegram account, with the meal and profile", call(base, t_new, {"action": "me"}),
          pred=lambda b: b["user"]["id"] == NEW_TG and b["user"]["telegram"] and b["user"]["apple"]
          and b["onboarding"] is False)
    check("sign in with Apple lands there too", apple(base, "sub.one"), pred=lambda b: b["created"] is False)

    # ---- an Apple-only account with meals joins a Telegram account with meals
    check("unlink Apple from the first Telegram account", call(base, tma, {"action": "auth_apple_unlink"}))
    three = check("another Apple-only account", apple(base, "sub.three"), pred=lambda b: b["created"])
    def grant_both(token, telegram):
        account = call(base, token, {"action": "me"})[1]["user"]["id"]
        for owner in (account, telegram):
            billing.grant_gift(conn, owner, 2, note="qa-link")
        return account

    def verify_rights(old, telegram):
        assert conn.execute("SELECT count(*) FROM billing_grants WHERE user_id=%s AND note='qa-link'",
                            (telegram,)).fetchone()[0] == 2
        assert not billing.premium_status(conn, old)["active"]
        assert billing.premium_status(conn, telegram)["active"]

    t3 = bearer(three.get("token", ""))
    old3 = grant_both(t3, e.UID)
    call(base, t3, {"action": "meal_add", "text": "борщ з хлібом"})  # noqa: i18n
    code, ver = link_code(e.UID)
    check("both have meals -> 409 with counts",
          call(base, t3, {"action": "auth_telegram_link", "code": code, "verifier": ver}), 409,
          pred=lambda b: b["apple"]["meals"] == 1 and b["telegram"]["meals"] >= 1)
    k = check("same code, keep telegram", call(base, t3, {"action": "auth_telegram_link", "code": code,
                                                          "verifier": ver, "keep": "telegram"}),
              pred=lambda b: b["joined"] == "moved")
    verify_rights(old3, e.UID)
    check("telegram diary kept", call(base, bearer(k.get("token", "")), {"action": "me"}),
          pred=lambda b: b["user"]["id"] == e.UID and b["user"]["apple"] is True)

    five = check("one more Apple-only account", apple(base, "sub.five"), pred=lambda b: b["created"])
    t5 = bearer(five.get("token", ""))
    old5 = grant_both(t5, NEW_TG)
    call(base, t5, {"action": "meal_add", "text": "омлет з двох яєць"})  # noqa: i18n
    code, ver = link_code(NEW_TG)
    check("Telegram side has another Apple ID -> 409",
          call(base, t5, {"action": "auth_telegram_link", "code": code, "verifier": ver}), 409,
          pred=lambda b: b.get("message"))
    check("unlink on the Telegram side", call(base, t_new, {"action": "auth_apple_unlink"}))
    code, ver = link_code(NEW_TG)
    check("both have meals again -> 409",
          call(base, t5, {"action": "auth_telegram_link", "code": code, "verifier": ver}), 409)
    code, ver = link_code(NEW_TG)
    k5 = check("keep apple", call(base, t5, {"action": "auth_telegram_link", "code": code, "verifier": ver,
                                             "keep": "apple"}), pred=lambda b: b["joined"] == "moved")
    verify_rights(old5, NEW_TG)
    day5 = call(base, bearer(k5.get("token", "")), {"action": "progress", "period": "week"})
    check("apple diary kept: one meal now", day5, pred=lambda b: b["days_logged"] == 1)

    # ---- deletion
    check("per-IP sign-in limit holds", apple(base, "sub.limit"), 429)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM app_auth_attempts")
    conn.commit()
    # ---- the Apple ID's own diary: joined to the Telegram one, or dropped
    from lib import history_check
    check("unlink before the merge", call(base, tma, {"action": "auth_apple_unlink"}))
    six = check("Apple-only with a diary", apple(base, "sub.six"), pred=lambda b: b["created"])
    t6 = bearer(six.get("token", ""))
    old6 = call(base, t6, {"action": "me"})[1]["user"]["id"]
    today = call(base, t6, {"action": "me"})[1]["today"]
    for text in ("борщ з хлібом", "омлет з двох яєць"):  # noqa: i18n
        call(base, t6, {"action": "meal_add", "text": text})
    for uid, ml in ((old6, 250), (e.UID, 300)):
        conn.execute("INSERT INTO water_logs (user_id, amount_ml) VALUES (%s, %s)", (uid, ml))
        conn.execute("DELETE FROM user_memory_facts WHERE user_id = %s", (uid,))
        conn.execute("INSERT INTO user_memory_facts (user_id, kind, text, status, source) "
                     "VALUES (%s, 'like', 'Tea', 'confirmed', 'user')", (uid,))
    for uid, allergens, own in ((old6, ["egg"], "мед"), (e.UID, ["soy"], "полуниця")):  # noqa: i18n
        call(base, t6 if uid == old6 else tma, {"action": "consent_set", "decision": "grant"})
        check(f"allergens of {uid == e.UID}", call(base, t6 if uid == old6 else tma, {
            "action": "health_set", "allergens": allergens, "custom": [own], "conditions": []}))
    for who, text in ((t6, "гості"), (t6, "болить живіт"), (tma, "подорож")):  # noqa: i18n
        check("note before joining", call(base, who, {"action": "day_note_add", "date": today, "text": text}))
    # An older day only the Apple diary has.
    conn.execute("UPDATE meals SET date = '2026-01-05' WHERE id = (SELECT max(id) FROM meals WHERE user_id = %s)", (old6,))
    conn.commit()

    def count(table, uid):
        return conn.execute(f"SELECT count(*) FROM {table} WHERE user_id = %s", (uid,)).fetchone()[0]

    tables = ("meals", "water_logs", "user_memory_facts")
    before = {t: (count(t, old6), count(t, e.UID)) for t in tables}
    settings = conn.execute("SELECT * FROM user_profiles WHERE user_id = %s", (e.UID,)).fetchone()

    def tie(**extra):
        nn = secrets.token_hex(32)
        return call(base, tma, {"action": "auth_apple_link", "nonce": nn,
                                "identity_token": af.token(extra.pop("sub", "sub.six"), nn), **extra})

    check("tie: asked first, with both counts", tie(), 409,
          pred=lambda b: b["can_merge"] and b["apple"]["meals"] == 2 and b["telegram"]["meals"] >= 1)
    check("tie: an unknown choice", tie(keep="apple"), 400)
    check("tie: a wrong count deletes nothing", tie(keep="telegram", meals=1), 409)
    check("tie: no count deletes nothing", tie(keep="telegram"), 409)
    assert before == {t: (count(t, old6), count(t, e.UID)) for t in tables}
    check("tie: join both", tie(keep="both"))
    conn.commit()
    after = {t: (count(t, old6), count(t, e.UID)) for t in tables}
    check("all meals and water are here, the same fact once", (200, after), pred=lambda x:
          x["meals"] == (0, sum(before["meals"])) and x["water_logs"] == (0, sum(before["water_logs"]))
          and x["user_memory_facts"] == (0, 1))
    check("notes of both days", (200, {}), pred=lambda _: (count("day_notes", old6), count("day_notes", e.UID)) == (0, 3))
    check("settings are the Telegram ones", (200, {}), pred=lambda _: settings == conn.execute(
        "SELECT * FROM user_profiles WHERE user_id = %s", (e.UID,)).fetchone())
    check("allergens of both", call(base, tma, {"action": "health_get"}), pred=lambda b:
          set(b["allergens"]) == {"egg", "soy"} and set(b["custom"]) == {"мед", "полуниця"})  # noqa: i18n
    for d in (today, "2026-01-05"):
        eaten = conn.execute("SELECT round(sum(calories)) FROM meals WHERE user_id = %s AND date = %s", (e.UID, d)).fetchone()[0]
        kept = conn.execute("SELECT round(total_calories) FROM daily_logs WHERE user_id = %s AND date = %s", (e.UID, d)).fetchone()[0]
        check(f"day total {d}", (200, {}), pred=lambda _, x=eaten, y=kept: x == y)
    with get_conn() as fresh:
        agree = history_check.report(fresh)
    check("totals, streak and facts agree", (200, agree), pred=lambda b:
          not (b["daily_totals"] or b["streaks"] or b["fact_duplicates"]))
    check("nothing left of the old account", (200, {}), pred=lambda _: not any(
        count(t, old6) for t in apple_login._data_tables()) and count("users", old6) == 0)
    check("its login is dead", call(base, t6, {"action": "me"}), 401)
    check("Apple now opens the joined diary", apple(base, "sub.six"), pred=lambda b: b["created"] is False)

    check("unlink again", call(base, tma, {"action": "auth_apple_unlink"}))
    seven = check("Apple-only to drop", apple(base, "sub.seven"), pred=lambda b: b["created"])
    t7 = bearer(seven.get("token", ""))
    old7 = call(base, t7, {"action": "me"})[1]["user"]["id"]
    call(base, t7, {"action": "meal_add", "text": "борщ з хлібом"})  # noqa: i18n
    conn.commit()
    mine = count("meals", e.UID)
    check("tie: keep only this diary", tie(sub="sub.seven", keep="telegram", meals=1))
    conn.commit()
    check("this one is untouched, the other is gone", (200, {}), pred=lambda _:
          count("meals", e.UID) == mine and count("meals", old7) == 0 and count("users", old7) == 0)

    # The same choice when an Apple-only account connects Telegram; «no» to health data stands.
    check("unlink once more", call(base, tma, {"action": "auth_apple_unlink"}))
    call(base, tma, {"action": "consent_set", "decision": "revoke"})
    eight = check("Apple-only connects Telegram", apple(base, "sub.eight"), pred=lambda b: b["created"])
    t8 = bearer(eight.get("token", ""))
    call(base, t8, {"action": "meal_add", "text": "борщ з хлібом"})  # noqa: i18n
    call(base, t8, {"action": "consent_set", "decision": "grant"})
    conn.commit()
    notes = count("day_notes", e.UID)
    for text in ("свято", "болить живіт"):  # noqa: i18n
        call(base, t8, {"action": "day_note_add", "text": text})
    call(base, t8, {"action": "health_set", "allergens": ["egg"], "custom": [], "conditions": []})
    code, ver = link_code(e.UID)
    check("connect: asked first", call(base, t8, {"action": "auth_telegram_link", "code": code, "verifier": ver}), 409,
          pred=lambda b: b["can_merge"])
    check("connect: join both", call(base, t8, {"action": "auth_telegram_link", "code": code, "verifier": ver,
                                                "keep": "both"}), pred=lambda b: b["token"])
    conn.commit()
    check("the plain note came along, the complaint did not", (200, {}), pred=lambda _: count("day_notes", e.UID) == notes + 1)
    check("one more meal, no health data", (200, {}), pred=lambda _: count("meals", e.UID) == mine + 1
          and count("user_health_profile", e.UID) == 0)

    four = check("Apple-only to delete", apple(base, "sub.four"), pred=lambda b: b["created"])
    check("account_delete", call(base, bearer(four.get("token", "")), {"action": "account_delete",
                                                                        "confirm": "DELETE"}))
    check("a new account next time", apple(base, "sub.four"), pred=lambda b: b["created"] is True)

    conn.close()
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err)
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
