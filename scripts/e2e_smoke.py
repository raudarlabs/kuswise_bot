"""End-to-end smoke of release-2-0 against a throwaway local Postgres.

Telegram and OpenAI are faked at the HTTP / client layer; everything else
(router, handlers, SQL) is real. Every flag is on. The bot's own inline
buttons are pressed (crawl) so most callback paths run at least once.
Prints every error-level log event with its traceback head, then scans
every text the bot sent for raw i18n keys, unfilled {placeholders} and None.

NEVER point it at a real database: it creates and deletes users. Use a
throwaway local Postgres, for example:

    python scripts/qa_local.py  # initdb, pg_ctl and other Postgres tools on PATH
    python scripts/qa_local.py e2e_smoke empty legacy

Env: E2E_FEATURES="" runs with every flag off (today's prod behaviour);
E2E_SEED_LEGACY=1 seeds a user who finished the old onboarding.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
os.chdir(REPO)
from qa_local import isolated_target, offline  # noqa: E402

if len(sys.argv) != 2:
    sys.exit("Use python scripts/qa_local.py")
try:
    isolated_target(sys.argv[1])
except ValueError as exc:
    sys.exit(str(exc))
offline()
os.environ.update({
    "TELEGRAM_BOT_TOKEN": "123456:TEST",
    "OPENAI_API_KEY": "sk-test",
    "WEBHOOK_SECRET": "x",
    "CRON_SECRET": "x",
    "FEATURES": ",".join(f"{f}=on" for f in (
        "diary_v2", "wellbeing", "memory", "billing", "privacy_cmds", "growth",
        "image_router", "insights", "routine", "app_ui", "app_login", "apple_login") + tuple(
        f for f in ("notify_hub",) if os.environ.get("E2E_NOTIFY_HUB"))),
    "VERCEL_URL": "kuswise-test.vercel.app",
    "TELEGRAM_BOT_USERNAME": "kuswise_test_bot",
})
os.environ["DATABASE_URL"] = sys.argv[1]
if os.environ.get("E2E_FEATURES") is not None:
    os.environ["FEATURES"] = os.environ["E2E_FEATURES"]

import httpx  # noqa: E402

ERRORS: list[dict] = []
SENT: list[dict] = []
_mid = [1000]


def _tg_result(method: str, payload: dict):
    _mid[0] += 1
    if method in ("sendMessage", "sendPhoto", "editMessageText", "sendDocument",
                  "sendInvoice", "copyMessage", "sendMediaGroup"):
        return {"message_id": _mid[0], "chat": {"id": payload.get("chat_id")},
                "date": int(time.time())}
    if method == "createInvoiceLink":
        return "https://t.me/$fakeinvoice"
    if method == "getFile":
        return {"file_id": "f", "file_path": "photos/f.jpg", "file_size": 1000}
    if method == "getMe":
        return {"id": 123456, "is_bot": True, "username": "kuswise_test_bot"}
    if method == "savePreparedInlineMessage":
        return {"id": "prep1", "expiration_date": int(time.time()) + 3600}
    return True


class _Resp:
    def __init__(self, body, status=200, content=b""):
        self._body = body
        self.status_code = status
        self.content = content or json.dumps(body).encode()
        self.text = self.content.decode("utf-8", "replace")
        self.headers = {}

    def json(self):
        return self._body

    def raise_for_status(self):
        return None


def _fake_post(self_or_url, url=None, **kw):
    if url is None:
        url = self_or_url
    url = str(url)
    if "api.telegram.org" in url:
        method = url.rsplit("/", 1)[-1]
        payload = kw.get("json") or kw.get("data") or {}
        SENT.append({"method": method, "payload": payload})
        return _Resp({"ok": True, "result": _tg_result(method, payload)})
    return _Resp({"ok": True})


def _fake_get(self_or_url, url=None, **kw):
    if url is None:
        url = self_or_url
    url = str(url)
    if "api.telegram.org/file" in url:
        return _Resp({}, content=b"\xff\xd8\xff" + b"0" * 500)
    if "api.telegram.org" in url:
        method = url.rsplit("/", 1)[-1]
        return _Resp({"ok": True, "result": _tg_result(method, kw.get("params") or {})})
    return _Resp({"status": 0, "product": {}})


httpx.Client.post = _fake_post
httpx.Client.get = _fake_get
httpx.post = _fake_post
httpx.get = _fake_get

ANALYSIS = {
    "is_food": True, "meal_name": "Borscht with bread", "description": "Borscht with bread",
    "nutrition": {"calories": 420, "protein_g": 14, "carbs_g": 55, "fat_g": 14,
                  "fiber_g": 6, "sugar_g": 9},
    "ingredients": [
        {"name": "borscht", "estimated_grams": 350, "estimated_calories": 250},
        {"name": "rye bread", "estimated_grams": 60, "estimated_calories": 150},
        {"name": "sour cream", "estimated_grams": 20, "estimated_calories": 20},
    ],
    "confidence": "medium", "health_notes": "", "meal_type": "lunch",
    "items": [], "facts": [], "route": "meal", "kind": "meal",
}
OPENAI_CALLS: list[str] = []


class _Msg:
    def __init__(self, content):
        self.content = content
        self.tool_calls = None
        self.refusal = None


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)
        self.finish_reason = "stop"


class _Completion:
    def __init__(self, content):
        self.choices = [_Choice(content)]
        self.usage = types.SimpleNamespace(prompt_tokens=100, completion_tokens=50,
                                           total_tokens=150)


class _Completions:
    def create(self, **kw):
        text = json.dumps(kw.get("messages"), ensure_ascii=False, default=str)[-400:]
        OPENAI_CALLS.append(text[:120])
        if kw.get("response_format") or "JSON" in text or "json" in text:
            return _Completion(json.dumps(ANALYSIS))
        return _Completion("Good day. Keep going.")


class _Transcriptions:
    def create(self, **kw):
        return types.SimpleNamespace(text="борщ з хлібом")  # noqa: i18n


class _Client:
    def with_options(self, **kw):
        return self

    chat = types.SimpleNamespace(completions=_Completions())
    audio = types.SimpleNamespace(transcriptions=_Transcriptions())


import lib.log as _log  # noqa: E402

_orig_emit = _log._emit


def _emit(level, event, fields):
    if level == "error":
        ERRORS.append({"event": event, "step": STEP[0], **{k: v for k, v in fields.items()
                                                          if k in ("error", "error_type", "traceback")}})
    if os.environ.get("E2E_VERBOSE"):
        _orig_emit(level, event, fields)


_log._emit = _emit

import lib.openai_client as oc  # noqa: E402

oc.get_client = lambda: _Client()
try:
    import lib.openai_voice as ov  # noqa: E402
    if hasattr(ov, "get_client"):
        ov.get_client = lambda: _Client()
except Exception:
    pass

import api.webhook as wh  # noqa: E402

STEP = ["init"]
UID = 777001
_uid_counter = [9000]


def _upd(**kw):
    _uid_counter[0] += 1
    return {"update_id": _uid_counter[0], **kw}


def _from(uid=UID):
    return {"id": uid, "is_bot": False, "first_name": "Test", "language_code": "uk"}


def text(t, uid=UID, reply_to=None):
    STEP[0] = f"text:{t[:40]}"
    msg = {"message_id": _uid_counter[0] + 50000, "date": int(time.time()),
           "chat": {"id": uid, "type": "private"}, "from": _from(uid), "text": t}
    if t.startswith("/"):
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(t.split()[0])}]
    if reply_to:
        msg["reply_to_message"] = {"message_id": reply_to, "from": {"id": 123456, "is_bot": True},
                                   "chat": {"id": uid, "type": "private"}, "date": 0, "text": "card"}
    _run(_upd(message=msg))


def photo(uid=UID):
    STEP[0] = "photo"
    msg = {"message_id": _uid_counter[0] + 50000, "date": int(time.time()),
           "chat": {"id": uid, "type": "private"}, "from": _from(uid),
           "photo": [{"file_id": "p1", "file_unique_id": "u1", "width": 800, "height": 600,
                      "file_size": 50000}]}
    _run(_upd(message=msg))


def voice(uid=UID):
    STEP[0] = "voice"
    msg = {"message_id": _uid_counter[0] + 50000, "date": int(time.time()),
           "chat": {"id": uid, "type": "private"}, "from": _from(uid),
           "voice": {"file_id": "v1", "file_unique_id": "v1", "duration": 4, "file_size": 9000}}
    _run(_upd(message=msg))


def press(data, message_id, uid=UID):
    STEP[0] = f"cb:{data}"
    cb = {"id": str(_uid_counter[0]), "from": _from(uid), "data": data,
          "chat_instance": "ci",
          "message": {"message_id": message_id, "date": int(time.time()),
                      "chat": {"id": uid, "type": "private"}, "text": "x",
                      "reply_markup": {"inline_keyboard": [[{"text": "b", "callback_data": data}]]}}}
    _run(_upd(callback_query=cb))


def _run(update):
    n = len(SENT)
    try:
        wh.process_update(update)
    except Exception as exc:  # process_update should never raise
        import traceback
        ERRORS.append({"event": "UNCAUGHT", "step": STEP[0], "error": repr(exc),
                       "traceback": traceback.format_exc()})
    return SENT[n:]


def buttons_since(n):
    out = []
    for s in SENT[n:]:
        p = s["payload"]
        rm = p.get("reply_markup")
        if isinstance(rm, str):
            try:
                rm = json.loads(rm)
            except Exception:
                rm = None
        if not isinstance(rm, dict):
            continue
        mid = _mid[0]
        for row in rm.get("inline_keyboard") or []:
            for b in row:
                if b.get("callback_data"):
                    out.append((b["callback_data"], p.get("message_id") or mid))
    return out


DANGEROUS = re.compile(r"(del|delete|erase|wipe|restart|reset)", re.I)


def crawl(start_n, budget=60, seen=None):
    seen = seen if seen is not None else set()
    queue = buttons_since(start_n)
    clicks = 0
    while queue and clicks < budget:
        data, mid = queue.pop(0)
        key = re.sub(r"\d+", "#", data)
        if key in seen or DANGEROUS.search(data):
            continue
        seen.add(key)
        n = len(SENT)
        press(data, mid)
        clicks += 1
        queue.extend(buttons_since(n))
    return clicks


def routine_flow(seen) -> int:
    """The "tell me about yourself" conversation, reminders on, one reminder
    through the real job handler (flag ``routine``)."""
    from lib import routine as rt, scheduler
    from lib.database import get_conn, get_profile
    if not rt.enabled(UID):
        n = len(SENT)
        press("rt:iv:start", _mid[0])          # must only answer "not available"
        if any(x["method"] == "sendMessage" for x in SENT[n:]):
            ERRORS.append({"event": "ROUTINE_NOT_GATED", "step": "routine"})
        return 0
    c = get_conn()
    profile = get_profile(c, UID) or {}
    answers = {"age": "34", "target": "60" if profile.get("goal") == "lose" else "90",
               "times": "сніданок о 8, обід о 13, вечеря о 19",  # noqa: i18n
               "foods": "гречка, курка, борщ", "water": "півтора літра",  # noqa: i18n
               "habits": "багато роботи, хочу без підрахунків"}  # noqa: i18n
    n = len(SENT)
    press("rt:iv:start", _mid[0])
    for key in rt.interview_questions(profile):
        text(answers[key])
    press("rt:iv:ok", _mid[0])
    press("rt:on:b", _mid[0])
    clicks = crawl(n, 40, seen)                # skip / stop / redo / toggles / example
    press("rt:on:b", _mid[0])                  # the crawl may have switched things off
    prefs = rt.get(c, UID)
    jobs = scheduler.pending(c, UID, rt.JOB_KIND)
    print(f"routine: meals={[m['time'] for m in prefs.meals]} water={prefs.water_times}"
          f" on={prefs.meals_on}/{prefs.water_on} jobs={len(jobs)} interview={prefs.interview}")
    if not (prefs.meals and prefs.meals_on and prefs.water_on and jobs):
        ERRORS.append({"event": "ROUTINE_NOT_SAVED", "step": "routine", "error": repr(prefs)})
    from lib.database import update_profile
    update_profile(c, UID, nudge_optout=0)     # /quiet was toggled by the crawl above
    # Tomorrow noon in the user's zone: daytime, and no meal in the last 90 min.
    from datetime import datetime, time as dtime, timedelta
    profile = get_profile(c, UID) or {}
    real_now = rt._now
    noon = datetime.combine(rt.local_day(profile) + timedelta(days=1), dtime(12, 0), rt._tz(profile))
    rt._now = lambda: noon
    from lib import notify
    real_local = notify._local
    if notify.enabled(UID):
        # The gate has its own clock and sees the user active a moment ago.
        notify._local = lambda conn, uid, p: noon
        with c.cursor() as cur:
            cur.execute("UPDATE notify_state SET last_active_at = now() - INTERVAL '1 hour', "
                        "unanswered = 0 WHERE user_id = %s", (UID,))
        c.commit()
    outcomes = []
    try:
        meal_job = next(j for j in jobs if j.payload["slot"].startswith("m:"))
        water_job = next(j for j in jobs if j.payload["slot"].startswith("w:"))
        for job in (meal_job, water_job, meal_job):     # the repeat must not send twice
            job.due_at = noon
            outcomes.append(rt._deliver(c, job, profile))
        rt.run_reminder(c, water_job)                   # the registered handler, end to end
    finally:
        rt._now = real_now
        notify._local = real_local
    print("routine reminders:", outcomes)
    if outcomes[0] != "sent" or outcomes[1] not in ("sent", "water_done") or outcomes[2] != "duplicate":
        ERRORS.append({"event": "ROUTINE_REMINDER", "step": "routine", "error": repr(outcomes)})
    c.close()
    return clicks


def _check_db(label):
    from lib.database import get_conn as gc
    from lib import billing
    c = gc()
    try:
        with c.cursor() as cur:
            cur.execute("select count(*) from billing_payments where user_id=%s", (UID,))
            pays = cur.fetchone()[0]
            cur.execute("select state, expires_at from billing_subscriptions where user_id=%s", (UID,))
            subs = cur.fetchall()
        assert pays == 1 and len(subs) == 1 and billing.is_premium(c, UID)
        assert subs[0][0] == ("active" if label == "after payment" else "canceled")
        print(f"[{label}] payments={pays} subs={subs} premium={billing.is_premium(c, UID)}")
    finally:
        c.close()


def main():
    from lib.database import get_conn, init_db
    conn = get_conn()
    init_db(conn)
    conn.close()
    seen: set[str] = set()
    total = 0

    if os.environ.get("E2E_SEED_LEGACY"):
        # A prod-like user who finished the old onboarding long ago.
        from lib import database as db
        c = get_conn()
        db.upsert_user(c, UID, "t", "Test")
        db.ensure_profile_row(c, UID)
        db.update_profile(c, UID, onboarding_step="done", daily_calorie_target=2100,
                          recommended_calorie_target=2100, age=34, sex="female", weight_kg=68,
                          height_cm=168, goal="lose", target_weight_kg=62, gym_per_week="1-2",
                          lang="uk", tz="Europe/Kyiv")
        c.commit()
        c.close()

    # A friend with an invite code, so /start ref_ runs.
    FRIEND = 777002
    n = len(SENT)
    text("/start", uid=FRIEND)
    text("гречка з куркою", uid=FRIEND)  # noqa: i18n

    n = len(SENT)
    text("/start ref_abc")
    total += crawl(n, 40, seen)
    n = len(SENT)
    text("борщ з хлібом")  # noqa: i18n
    card = _mid[0]
    total += crawl(n, 60, seen)
    text("там було 2 скибки хліба", reply_to=card)  # noqa: i18n
    text("після цього болить живіт", reply_to=card)  # noqa: i18n
    n = len(SENT)
    photo()
    total += crawl(n, 30, seen)
    n = len(SENT)
    voice()
    total += crawl(n, 20, seen)

    for cmd in ("/today", "/meals", "/yesterday", "/history", "/streak", "/goals", "/water",
                "/profile", "/premium", "/paysupport", "/memory", "/report", "/ask",
                "/ask_new", "/plan", "/recipes", "/fav", "/recent", "/aliases", "/health",
                "/language", "/timezone", "/quiet", "/recap", "/scan", "/menu", "/ai",
                "/suggest_meal", "/help", "/privacy", "/terms", "/export", "/skip", "/routine"):
        n = len(SENT)
        text(cmd)
        total += crawl(n, 25, seen)
    text("/ask що я їв сьогодні?")  # noqa: i18n
    text("можна мені торт?")  # noqa: i18n

    total += routine_flow(seen)

    # Stars payment: pre-checkout and successful payment.
    STEP[0] = "pre_checkout"
    from lib import billing, flags
    offered = flags.is_enabled("billing", UID)
    invoices = [s["payload"].get("payload") for s in SENT
                if s["method"] in ("sendInvoice", "createInvoiceLink")]
    payload = next((p for p in invoices if (billing.parse_payload(p) or {}).get("plan") == billing.PLAN_MONTH),
                   None)
    if offered:
        assert payload, "The monthly checkout never opened"
    else:
        payload = billing.make_payload(billing.PLAN_MONTH, UID)
    amount = billing.PRICE_MONTH_STARS
    answers = _run(_upd(pre_checkout_query={"id": "pcq1", "from": _from(), "currency": "XTR",
                                            "total_amount": amount, "invoice_payload": payload}))
    replies = [s["payload"]["ok"] for s in answers if s["method"] == "answerPreCheckoutQuery"]
    assert replies == [offered], replies
    print(f"pre-checkout {amount} Stars accepted={offered}")
    if offered:
        STEP[0] = "successful_payment"
        _run(_upd(message={"message_id": 99999, "date": int(time.time()),
                           "chat": {"id": UID, "type": "private"}, "from": _from(),
                           "successful_payment": {"currency": "XTR", "total_amount": amount,
                                                  "invoice_payload": payload,
                                                  "telegram_payment_charge_id": "tgch1",
                                                  "provider_payment_charge_id": "",
                                                  "subscription_expiration_date": int(time.time()) + 30 * 86400,
                                                  "is_recurring": True, "is_first_recurring": True}}))
        STEP[0] = "subscription_update"
        _check_db("after payment")
        _run(_upd(subscription={"user": _from(), "state": "canceled", "invoice_payload": payload,
                                "telegram_payment_charge_id": "tgch1"}))
        _check_db("after cancel")
    text("/premium")
    STEP[0] = "my_chat_member"
    _run(_upd(my_chat_member={"chat": {"id": UID, "type": "private"}, "from": _from(),
                              "date": int(time.time()),
                              "old_chat_member": {"status": "member", "user": {"id": 123456}},
                              "new_chat_member": {"status": "kicked", "user": {"id": 123456}}}))
    text("/today")  # unblocks

    # Group chat: must stay silent.
    STEP[0] = "group"
    before = len(SENT)
    _run(_upd(message={"message_id": 5, "date": int(time.time()),
                       "chat": {"id": -100, "type": "group"}, "from": _from(), "text": "hi"}))
    if len(SENT) != before:
        ERRORS.append({"event": "GROUP_NOT_SILENT", "step": "group"})

    # Crons.
    import importlib
    for mod, fn in (("api.cron_midnight_reset", "run_midnight_reset"),
                    ("api.cron_good_morning", None), ("api.cron_daily_summary", None),
                    ("api.cron_weekly_weight_checkin", None), ("api.cron_scheduler", None),
                    ("api.cron_health_monitor", None)):
        STEP[0] = f"cron:{mod}"
        m = importlib.import_module(mod)
        f = getattr(m, fn) if fn else next(
            getattr(m, a) for a in dir(m) if a.startswith("run_") and callable(getattr(m, a)))
        try:
            res = f()
            print(f"{mod}: ok={res.get('ok') if isinstance(res, dict) else res}"
                  f" errors={(res or {}).get('errors') if isinstance(res, dict) else ''}")
        except Exception as exc:
            import traceback
            ERRORS.append({"event": "CRON_RAISED", "step": STEP[0], "error": repr(exc),
                           "traceback": traceback.format_exc()})

    # Finally /delete with confirmation.
    n = len(SENT)
    text("/delete")
    for data, mid in buttons_since(n):
        if ":y:" in data:
            press(data, mid)
            break
    from lib.database import get_conn as gc
    c = gc()
    with c.cursor() as cur:
        cur.execute("select count(*) from users where user_id=%s", (UID,))
        left = cur.fetchone()[0]
    c.close()
    print(f"user rows after /delete: {left}")
    assert left == 0

    print(f"\nupdates sent: {_uid_counter[0] - 9000}, bot API calls: {len(SENT)},"
          f" button clicks: {total} ({len(seen)} distinct), openai calls: {len(OPENAI_CALLS)}")
    prefixes: dict[str, int] = {}
    for key in seen:
        prefixes[key.split(":")[0]] = prefixes.get(key.split(":")[0], 0) + 1
    print("buttons by prefix:", ", ".join(f"{k}={v}" for k, v in sorted(prefixes.items())))
    print(f"ERRORS: {len(ERRORS)}")
    by_event: dict = {}
    for e in ERRORS:
        by_event.setdefault(e["event"], []).append(e)
    for ev, items in by_event.items():
        e = items[0]
        tb = (e.get("traceback") or "").strip().splitlines()
        where = [ln.strip() for ln in tb if ln.strip().startswith("File ")][-2:]
        print(f"\n== {ev} x{len(items)}  first at step {e['step']}")
        print("   ", (e.get("error_type") or ""), (e.get("error") or "")[:300])
        for w in where:
            print("    ", w[:200])


if __name__ == "__main__":
    main()


def scan_texts():
    import lib.i18n as i18n
    keys = set()
    for lang in ("uk", "en"):
        try:
            i18n.t("x", locale=lang)
        except Exception:
            pass
    import glob
    for f in glob.glob(f"{REPO}/lib/i18n/**/*.json", recursive=True):
        try:
            keys |= set(json.load(open(f, encoding="utf-8")).keys())
        except Exception:
            pass
    bad = []
    for s in SENT:
        p = s["payload"]
        texts = [p.get("text"), p.get("caption"), p.get("description"), p.get("title")]
        rm = p.get("reply_markup")
        if isinstance(rm, str):
            try:
                rm = json.loads(rm)
            except Exception:
                rm = None
        for row in (rm or {}).get("inline_keyboard") or [] if isinstance(rm, dict) else []:
            for b in row:
                texts.append(b.get("text"))
        for t in texts:
            if not isinstance(t, str):
                continue
            for tok in re.findall(r"\b[a-z][a-z0-9_]*\.[a-z0-9_.]+\b", t):
                if tok in keys:
                    bad.append(("RAW_KEY", s["method"], tok, t[:120]))
            if re.search(r"\{[a-z_]+\}", t):
                bad.append(("PLACEHOLDER", s["method"], re.search(r"\{[a-z_]+\}", t).group(0), t[:120]))
            if re.search(r"\bNone\b|\bnan\b|Traceback", t):
                bad.append(("NONE", s["method"], "", t[:160]))
    seen = set()
    for b in bad:
        if (b[0], b[2], b[3][:40]) in seen:
            continue
        seen.add((b[0], b[2], b[3][:40]))
        print("TEXT", b)
    print(f"text issues: {len(seen)}")
    # Language mix: user is uk; english-only replies?
    en_only = [s["payload"].get("text", "")[:100] for s in SENT
               if isinstance(s["payload"].get("text"), str) and s["payload"].get("chat_id") == UID
               and re.search(r"[A-Za-z]{4,}", s["payload"]["text"])
               and not re.search(r"[А-Яа-яІіЇїЄєҐґ]", s["payload"]["text"])]
    for t in sorted(set(en_only))[:15]:
        print("EN-ONLY", repr(t))
    return len(seen)


if __name__ == "__main__":
    issues = scan_texts()
    if ERRORS or issues:
        raise SystemExit(1)
