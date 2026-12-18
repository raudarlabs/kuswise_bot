"""Stream J — growth and the Mini App (api/dashboard.py, api/scan.py,
lib/share.py, lib/referrals.py, lib/handlers/guest.py).

No network and no database: Telegram calls are recorded, storage is an
in-memory stand-in with the same uniqueness rules as the migrations, and
SQL is guarded by source checks.
"""
from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


MINIAPP_PAGES = ("api/dashboard.py", "api/scan.py")


# ---------------------------------------------------------------------------
# Mini App domain rule (Bot API 10.2, PLATFORM_CHECKS.md §10, plan 1.8)
# ---------------------------------------------------------------------------

def test_miniapp_urls_share_one_host():
    """Every Mini App button (dashboard, scanner, menu button) is built from
    the same ``_resolve_host()``: the launch origin and the page origin are
    the same for all of them."""
    from lib import telegram_helpers as th
    dash = th._dashboard_url("uk")
    scan = th._scan_url("en")
    assert dash.startswith("https://") and scan.startswith("https://")
    host = lambda u: u.split("/")[2]  # noqa: E731
    assert host(dash) == host(scan)
    src = _src("lib", "telegram_helpers.py")
    # No other place hand-builds a web_app URL.
    for m in re.finditer(r'"web_app"\s*:\s*\{\s*"url"\s*:\s*([^}]+)\}', src):
        assert "_url(" in m.group(1), m.group(0)


def test_miniapp_pages_never_leave_their_origin():
    """The rule blocks Telegram.WebApp methods on any page whose origin
    differs from the launch origin. Our pages must not navigate, frame or
    redirect anywhere else: no iframes, no window.open / location
    assignment, no meta refresh, no server redirects, and every request /
    form goes to the page's own path or a relative /api/ path."""
    for path in MINIAPP_PAGES:
        src = _src(path)
        low = src.lower()
        assert "<iframe" not in low, path
        assert "window.open(" not in src, path
        assert not re.search(r"location\.(href|assign|replace)\s*[=(]", src), path
        assert "http-equiv=\"refresh\"" not in low, path
        assert not re.search(r"send_response\(\s*30[1278]", src), path
        assert "\"location\"" not in low, path
        for m in re.finditer(r"fetch\(\s*([^,)]+)", src):
            target = m.group(1).strip()
            assert target in ("window.location.pathname", "'/api/barcode'"), (path, target)
        for m in re.finditer(r"form\.action\s*=\s*([^;]+);", src):
            assert m.group(1).strip() == "window.location.pathname", (path, m.group(0))
        # Plain links to other sites would open inside the Mini App webview.
        assert not re.search(r"<a\s[^>]*href=[\"']https?://", src, re.I), path


def test_telegram_webapp_methods_only_on_miniapp_pages():
    """New Mini App methods (openInvoice, shareToStory, shareMessage,
    requestEmojiStatusAccess, addToHomeScreen, …) work only from the launch
    origin, so they must only appear on /api/dashboard and /api/scan —
    never on a public page such as a report (PLATFORM_CHECKS §10.3 p. 3)."""
    methods = ("openInvoice", "shareToStory", "shareMessage",
               "requestEmojiStatusAccess", "addToHomeScreen",
               "checkHomeScreenStatus", "openTelegramLink", "Telegram.WebApp")
    api_dir = os.path.join(ROOT, "api")
    for name in sorted(os.listdir(api_dir)):
        if not name.endswith(".py") or f"api/{name}" in MINIAPP_PAGES:
            continue
        src = _src("api", name)
        for meth in methods:
            assert meth not in src, f"{meth} used in api/{name}"


# ---------------------------------------------------------------------------
# CSP and third-party scripts (FIX_PLAN 2.15, 2.17)
# ---------------------------------------------------------------------------

def _script_srcs(html: str) -> list[str]:
    return re.findall(r"<script[^>]*\ssrc=\"([^\"]+)\"", html)


def test_dashboard_csp_strict():
    from api import dashboard as dash
    csp = dash._csp_with_nonce("abc")
    assert "'nonce-abc'" in csp
    assert "base-uri 'none'" in csp
    assert "form-action 'self'" in csp
    assert "default-src 'none'" in csp
    # Only the exact SDK file, not the whole of telegram.org; no 'self'
    # scripts, no unsafe-inline/eval for scripts.
    script = [d for d in csp.split(";") if d.strip().startswith("script-src")][0]
    assert dash.TELEGRAM_SDK_URL in script
    assert "https://telegram.org " not in script + " "
    assert "'self'" not in script and "unsafe" not in script
    none = dash._csp_no_script()
    assert "nonce" not in none and "script-src" not in none
    assert "default-src 'none'" in none and "form-action 'none'" in none


def test_dashboard_pages_load_only_pinned_scripts():
    from api import dashboard as dash
    boot = dash._render_bootstrap(nonce="n1", locale="uk")
    assert _script_srcs(boot) == [dash.TELEGRAM_SDK_URL]
    assert ".innerHTML" not in boot  # showError builds DOM nodes
    src = _src("api", "dashboard.py")
    for s in _script_srcs(src):
        assert s == "__TG_SDK__", s


def test_dashboard_user_data_substituted_last(monkeypatch):
    """A meal named like a placeholder must come out verbatim."""
    from api import dashboard as dash
    evil = "__NONCE__ __LABEL_WATER__ __TG_SDK__ </script>"

    def fake_data(user, locale="en", **kw):
        return {"user": {"first_name": evil}, "today": "2027-01-10",
                "today_blob": {}, "history": {}, "targets": {}}
    monkeypatch.setattr(dash, "_load_initial_data", fake_data)
    html = dash._render_dashboard({"id": 1}, nonce="NONCE123", locale="en")
    data_part = html.split('id="__data__">', 1)[1].split("</script>", 1)[0]
    assert "__NONCE__ __LABEL_WATER__ __TG_SDK__" in data_part
    assert "NONCE123" not in data_part
    assert "</script>" not in data_part  # escaped by _json_for_script


def test_scanner_third_party_script_pinned_with_sri():
    from api import scan
    csp = scan._csp("n")
    script = [d for d in csp.split(";") if d.strip().startswith("script-src")][0]
    assert scan._HTML5QR_CDN in script and scan._TELEGRAM_SDK in script
    assert "https://cdn.jsdelivr.net " not in script + " "
    assert "@2.3.8/" in scan._HTML5QR_CDN  # exact version, never @latest
    assert scan._HTML5QR_SRI.startswith("sha256-") and len(scan._HTML5QR_SRI) > 40
    img = [d for d in csp.split(";") if d.strip().startswith("img-src")][0]
    assert "https:" not in img
    assert "base-uri 'none'" in csp
    connect = [d for d in csp.split(";") if d.strip().startswith("connect-src")][0]
    assert connect.strip() == "connect-src 'self'"
    src = _src("api", "scan.py")
    assert 'integrity="__SRI__" crossorigin="anonymous"' in src
    srcs = _script_srcs(src)
    assert srcs == ["__TG_SDK__", "__CDN__"], srcs


# ---------------------------------------------------------------------------
# Shared fakes
# ---------------------------------------------------------------------------

import json  # noqa: E402
import subprocess  # noqa: E402
import shutil  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402

from lib import flags, referrals, share  # noqa: E402

T0 = datetime(2027, 3, 1, 12, 0, tzinfo=timezone.utc)
INVITER, FRIEND, OTHER = 1001, 2002, 3003


class MemStore:
    """Mirror of referrals.PgStore (table user_growth + meals reads)."""

    def __init__(self):
        self.rows: dict[int, dict] = {}
        self.meal_days: dict[int, set[str]] = {}

    def get(self, uid):
        r = self.rows.get(uid)
        return dict(r) if r else None

    def ensure(self, uid, now):
        self.rows.setdefault(uid, {c: None for c in referrals._COLS} | {
            "user_id": uid, "ref_bonus_days": 0, "created_at": now})

    def set_code(self, uid, code):
        if any(r.get("ref_code") == code for r in self.rows.values()):
            return False
        if self.rows[uid].get("ref_code"):
            return False
        self.rows[uid]["ref_code"] = code
        return True

    def owner_of(self, code):
        return next((u for u, r in self.rows.items() if r.get("ref_code") == code), None)

    def attach(self, uid, code, via, now):
        r = self.rows[uid]
        if r.get("referred_by_code"):
            return False
        r.update(referred_by_code=code, ref_via=via, ref_status="pending", ref_joined_at=now)
        return True

    def claim(self, uid):
        r = self.rows.get(uid)
        if not r or r.get("ref_status") != "pending":
            return False
        r["ref_status"] = "claimed"
        return True

    def decide(self, uid, status, reason, now, bonus_days=0):
        self.rows[uid].update(ref_status=status, ref_reason=reason, ref_decided_at=now,
                              ref_bonus_days=bonus_days)

    def rewards_since(self, code, since):
        return sum(1 for r in self.rows.values() if r.get("referred_by_code") == code
                   and r.get("ref_status") == "rewarded" and r.get("ref_bonus_days")
                   and r["ref_decided_at"] >= since)

    def bonus_days_total(self, code):
        return sum(r.get("ref_bonus_days") or 0 for r in self.rows.values()
                   if r.get("referred_by_code") == code)

    def invitee_counts(self, code):
        out = {}
        for r in self.rows.values():
            if r.get("referred_by_code") == code:
                out[r["ref_status"]] = out.get(r["ref_status"], 0) + 1
        return out

    def pending_invitees(self, code, limit=20):
        return [u for u, r in self.rows.items()
                if r.get("referred_by_code") == code and r.get("ref_status") == "pending"][:limit]

    def pending(self, limit=500):
        return [u for u, r in self.rows.items() if r.get("ref_status") == "pending"][:limit]

    def active_days(self, uid, since_date):
        return len([d for d in self.meal_days.get(uid, set()) if d >= since_date])

    def has_meals(self, uid):
        return bool(self.meal_days.get(uid))

    def set_emoji(self, uid, granted_at=referrals._UNSET, set_at=referrals._UNSET,
                  value=referrals._UNSET):
        r = self.rows[uid]
        for col, val in (("emoji_granted_at", granted_at), ("emoji_set_at", set_at),
                         ("emoji_value", value)):
            if val is not referrals._UNSET:
                r[col] = val

    def emoji_users(self, limit=500):
        return [u for u, r in self.rows.items() if r.get("emoji_granted_at")][:limit]


@pytest.fixture
def growth(monkeypatch):
    """growth + billing on, in-memory referral store, recorded grants,
    messages and Bot API calls."""
    monkeypatch.setenv("FEATURES", "growth=on,billing=on")
    store = MemStore()
    monkeypatch.setattr(referrals, "store_for", lambda conn: store)
    grants: list[tuple] = []

    from lib import billing

    def fake_gift(conn, uid, days, note="", source="gift", now=None):
        grants.append((uid, days, source))
        return (now or T0) + timedelta(days=days)
    monkeypatch.setattr(billing, "grant_gift", fake_gift)
    sent: list[tuple] = []
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "send_message", lambda chat, text, reply_markup=None: sent.append((chat, text)) or {"ok": True})
    calls: list[tuple] = []

    def fake_call(method, json=None, data=None, files=None, timeout=10):
        calls.append((method, json))
        if method == "savePreparedInlineMessage":
            return {"ok": True, "result": {"id": "prep1", "expiration_date": 1}}
        return {"ok": True, "result": True}
    monkeypatch.setattr(th, "_call", fake_call)
    monkeypatch.setattr(referrals, "_locale", lambda conn, uid: "uk")
    return {"store": store, "grants": grants, "sent": sent, "calls": calls}


# ---------------------------------------------------------------------------
# Referrals (N14)
# ---------------------------------------------------------------------------

def _invite(store, uid=INVITER):
    code = referrals.code_for(None, uid, now=T0)
    return f"ref_{code}", code


def test_referral_code_and_link(growth):
    param, code = _invite(growth["store"])
    assert len(code) == referrals.CODE_LEN
    assert referrals.code_for(None, INVITER) == code  # stable
    assert referrals.parse_code(param) == code
    assert referrals.parse_code("ref_0OIl1xyz") is None  # alphabet check
    assert referrals.parse_code("guest") is None
    assert referrals.invite_link(code).endswith(f"?start=ref_{code}")
    assert len(param) <= 64  # Telegram start parameter limit


def test_referral_attach_rules(growth, monkeypatch):
    store = growth["store"]
    param, code = _invite(store)
    # unknown code, self-invite
    assert referrals.attach(None, FRIEND, "ref_abcdefgh", None, now=T0) == "unknown_code"
    assert referrals.attach(None, INVITER, param, None, now=T0) == "self"
    # an existing user (finished onboarding or has meals) cannot be attached
    monkeypatch.setattr("lib.database.profile_is_complete", lambda p: bool(p and p.get("done")))
    assert referrals.attach(None, OTHER, param, {"done": True}, now=T0) == "not_new"
    store.meal_days[OTHER] = {"2027-02-01"}
    assert referrals.attach(None, OTHER, param, None, now=T0) == "not_new"
    # brand-new user: attached once, the first inviter wins
    assert referrals.attach(None, FRIEND, param, None, now=T0) == "attached"
    assert store.rows[FRIEND]["referred_by_code"] == code
    assert store.rows[FRIEND]["ref_status"] == "pending"
    _p2, _c2 = _invite(store, OTHER)
    assert referrals.attach(None, FRIEND, _p2, None, now=T0) == "already"
    assert store.rows[FRIEND]["referred_by_code"] == code
    # the inviter's growth flag must be on
    monkeypatch.setenv("FEATURES", "growth=testers")
    monkeypatch.setenv("FEATURE_TESTERS", str(FRIEND))
    assert referrals.attach(None, 4004, param, None, now=T0) == "flag_off"


def test_referral_rewards_both_after_real_use(growth):
    store, grants = growth["store"], growth["grants"]
    param, code = _invite(store)
    referrals.attach(None, FRIEND, param, None, now=T0)
    assert referrals.check(None, FRIEND, now=T0) == "waiting"
    store.meal_days[FRIEND] = {"2027-03-01"}
    assert referrals.check(None, FRIEND, now=T0 + timedelta(hours=5)) == "waiting"
    store.meal_days[FRIEND].add("2027-03-02")
    assert referrals.check(None, FRIEND, now=T0 + timedelta(days=1)) == "rewarded"
    assert grants == [(FRIEND, 7, "referral"), (INVITER, 7, "referral")]
    assert store.rows[FRIEND]["ref_status"] == "rewarded"
    # once only
    assert referrals.check(None, FRIEND, now=T0 + timedelta(days=2)) == "not_pending"
    assert len(grants) == 2
    assert {c for c, _ in growth["sent"]} == {FRIEND, INVITER}


def test_referral_claim_is_atomic(growth):
    store = growth["store"]
    param, _ = _invite(store)
    referrals.attach(None, FRIEND, param, None, now=T0)
    store.meal_days[FRIEND] = {"2027-03-01", "2027-03-02"}
    assert store.claim(FRIEND) is True       # another request got there first
    assert referrals.check(None, FRIEND, now=T0) == "not_pending"
    assert growth["grants"] == []


def test_referral_inviter_caps(growth):
    store, grants = growth["store"], growth["grants"]
    param, code = _invite(store)
    for i in range(referrals.MAX_REWARDS_30D + 1):
        uid = 5000 + i
        referrals.attach(None, uid, param, None, now=T0)
        store.meal_days[uid] = {"2027-03-01", "2027-03-02"}
        referrals.check(None, uid, now=T0 + timedelta(days=1, minutes=i))
    inviter_grants = [g for g in grants if g[0] == INVITER]
    assert len(inviter_grants) == referrals.MAX_REWARDS_30D
    last = store.rows[5000 + referrals.MAX_REWARDS_30D]
    assert last["ref_status"] == "rewarded" and last["ref_reason"] == "cap_30d"
    assert (5000 + referrals.MAX_REWARDS_30D, 7, "referral") in grants  # friend still gets it
    assert referrals.MAX_BONUS_DAYS_TOTAL >= referrals.BONUS_DAYS


def test_referral_expires_and_inviter_gone(growth):
    store, grants = growth["store"], growth["grants"]
    param, code = _invite(store)
    referrals.attach(None, FRIEND, param, None, now=T0)
    late = T0 + timedelta(days=referrals.QUALIFY_WINDOW_DAYS + 1)
    assert referrals.check(None, FRIEND, now=late) == "expired"
    assert store.rows[FRIEND]["ref_status"] == "expired"
    # inviter deleted their data: the friend still gets the days
    referrals.attach(None, OTHER, param, None, now=T0)
    store.meal_days[OTHER] = {"2027-03-01", "2027-03-02"}
    del store.rows[INVITER]
    assert referrals.check(None, OTHER, now=T0 + timedelta(days=1)) == "rewarded_friend_only"
    assert grants == [(OTHER, 7, "referral")]


def test_referral_sweep_and_summary(growth):
    store = growth["store"]
    param, code = _invite(store)
    referrals.attach(None, FRIEND, param, None, now=T0)
    referrals.attach(None, OTHER, param, None, now=T0)
    store.meal_days[FRIEND] = {"2027-03-01", "2027-03-02"}
    counts = referrals.sweep(None, now=T0 + timedelta(days=1))
    assert counts == {"rewarded": 1, "waiting": 1}
    s = referrals.summary(None, INVITER)
    assert s["invited"] == 2 and s["rewarded"] == 1 and s["pending"] == 1


def test_referral_inviter_stored_by_code_not_id():
    src = _src("lib", "migrations", "m260_user_growth.py")
    assert "referred_by_code TEXT" in src
    assert "referrer_id" not in src and "inviter_id" not in src
    from lib import privacy
    assert privacy.USER_TABLES["user_growth"] == "user_id"
    from lib.migrations import RANGES
    lo, hi = RANGES["J"]
    assert lo <= 260 <= hi


def test_invite_message_and_callback(growth):
    text, kb = referrals.invite_message(None, INVITER, "uk")
    btn = kb["inline_keyboard"][0][0]
    assert btn["url"].startswith("https://t.me/share/url?")
    assert "ref_" in text
    answered = []
    import lib.telegram_helpers as th
    th_answer = th.answer_callback_query
    try:
        th.answer_callback_query = lambda cid, text=None: answered.append(text)
        referrals.handle_callback(None, {"id": "c1", "data": "ref:show", "from": {"id": INVITER}}, {"lang": "uk"})
    finally:
        th.answer_callback_query = th_answer
    assert growth["sent"] and growth["sent"][-1][0] == INVITER


# ---------------------------------------------------------------------------
# Share card, tokens, emoji status (N27, N29)
# ---------------------------------------------------------------------------

def test_share_token_roundtrip_and_tamper():
    tok = share.sign_token(42, "story", "uk", now=1000.0)
    assert share.verify_token(tok, now=1001.0) == {"user_id": 42, "kind": "story", "locale": "uk"}
    assert share.verify_token(tok, now=1000.0 + share.TOKEN_TTL_S + 1) is None
    p, sig = tok.split(".")
    forged = share._b64(share._unb64(p).replace(b"42.", b"43.")) + "." + sig
    assert share.verify_token(forged, now=1001.0) is None
    assert share.verify_token("garbage", now=1.0) is None
    with pytest.raises(ValueError):
        share.sign_token(1, "selfie", "uk")


def test_effective_streak_rules():
    row = {"current_streak": 5, "last_log_date": "2027-03-10", "freeze_days_remaining": 1}
    assert share.effective_streak(row, "2027-03-10") == 5
    assert share.effective_streak(row, "2027-03-11") == 5
    assert share.effective_streak(row, "2027-03-12") == 5      # freeze covers one gap
    assert share.effective_streak({**row, "freeze_days_remaining": 0}, "2027-03-12") == 0
    assert share.effective_streak(row, "2027-03-14") == 0
    assert share.effective_streak(None, "2027-03-14") == 0


def test_card_is_privacy_safe_and_renders():
    stats = {"streak": 12, "days_logged": 6, "meals": 17, "best": 20}
    for loc in ("uk", "en"):
        lines = share.card_lines(stats, loc)
        joined = " ".join(lines.values()).lower()
        for banned in ("kcal", "ккал", " kg", " кг", "weight", "вага", "калор"):
            assert banned not in joined, (loc, banned)
        for kind in share.CARD_KINDS:
            jpeg = share.render_card(stats, loc, kind, invite_url="https://t.me/x?start=ref_abcdefgh")
            assert jpeg[:3] == b"\xff\xd8\xff" and len(jpeg) < share.MAX_IMAGE_BYTES
    assert "12" in share.share_caption(stats, "uk", "https://t.me/x")


def test_prepare_share_message(growth):
    res = share.prepare_share_message(7, "https://h/api/dashboard?img=t", "cap", "Try", "https://t.me/x")
    assert res == {"id": "prep1", "expiration_date": 1}
    method, payload = growth["calls"][-1]
    assert method == "savePreparedInlineMessage"
    assert payload["result"]["type"] == "photo"
    assert payload["result"]["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://t.me/x"
    assert payload["allow_bot_chats"] is False


def test_emoji_ids_and_choice():
    ids = share.emoji_ids("1:111, 3:333,7:777,bad,x:9")
    assert ids == {1: "111", 3: "333", 7: "777"}
    assert share.emoji_for_streak(0, ids) is None
    assert share.emoji_for_streak(2, ids) == "111"
    assert share.emoji_for_streak(30, ids) == "777"
    assert share.emoji_ids("555") == {1: "555"}


def test_emoji_status_consent_refresh_and_revoke(growth, monkeypatch):
    monkeypatch.setenv("STREAK_EMOJI_IDS", "1:111,7:777")
    calls = growth["calls"]
    res = share.enable_emoji_status(None, INVITER, 3, now=T0)
    assert res["ok"] and res["emoji_id"] == "111"
    method, payload = calls[-1]
    assert method == "setUserEmojiStatus"
    assert payload["emoji_status_custom_emoji_id"] == "111"
    assert payload["emoji_status_expiration_date"] == int((T0 + timedelta(hours=48)).timestamp())
    n = len(calls)
    assert share.refresh_emoji_status(None, INVITER, 3, now=T0 + timedelta(hours=1))["reason"] == "unchanged"
    assert len(calls) == n  # no Telegram call when nothing changed
    assert share.refresh_emoji_status(None, INVITER, 8, now=T0 + timedelta(hours=2))["emoji_id"] == "777"
    assert share.refresh_emoji_status(None, INVITER, 8, now=T0 + timedelta(hours=30))["reason"] == "set"
    assert share.refresh_emoji_status(None, INVITER, 0, now=T0 + timedelta(hours=31))["reason"] == "cleared"
    assert calls[-1][1]["emoji_status_custom_emoji_id"] == ""
    share.disable_emoji_status(None, INVITER, now=T0)
    assert share.refresh_emoji_status(None, INVITER, 5)["reason"] == "no_consent"


def test_emoji_status_revoked_by_telegram(growth, monkeypatch):
    monkeypatch.setenv("STREAK_EMOJI_IDS", "1:111")
    share.enable_emoji_status(None, INVITER, 2, now=T0)
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "_call", lambda m, json=None, **k: {
        "ok": False, "error_code": 400, "description": "Bad Request: USER_PERMISSION_DENIED access"})
    res = share.refresh_emoji_status(None, INVITER, 9, now=T0 + timedelta(days=1))
    assert res["reason"] == "revoked"
    assert growth["store"].rows[INVITER]["emoji_granted_at"] is None


# ---------------------------------------------------------------------------
# Guest mode (N28)
# ---------------------------------------------------------------------------

from lib.handlers import guest  # noqa: E402


def _guest_update(text="@kuswise_bot скільки тут калорій?", photo=None, reply=None,  # noqa: i18n
                  caller=None, uid=FRIEND):
    msg = {"message_id": 1, "guest_query_id": "gq1",
           "guest_bot_caller_user": caller or {"id": uid, "is_bot": False, "language_code": "uk"},
           "guest_bot_caller_chat": {"id": -100, "type": "group"},
           "text": text}
    if photo:
        msg["photo"] = photo
    if reply:
        msg["reply_to_message"] = reply
    return {"update_id": 9, "guest_message": msg}


@pytest.fixture
def guest_env(growth, monkeypatch):
    from lib import quotas
    allowed = {"v": True}
    monkeypatch.setattr(quotas, "consume", lambda conn, uid, action: quotas.QuotaResult(
        allowed["v"], "ok" if allowed["v"] else "over", "free", limit=5, used=1))
    import lib.openai_vision as ov
    seen = {}

    def fake_photo(image, language="English", **k):
        seen["photo"] = (image, language)
        return {"dish_name": "Борщ", "nutrition": {"calories": 320.4, "protein_g": 12, "carbs_g": 30, "fat_g": 14}}, ""  # noqa: i18n

    def fake_text(desc, language="English", **k):
        seen["text"] = desc
        return {"dish_name": "Omelette", "nutrition": {"calories": 250, "protein_g": 18, "carbs_g": 2, "fat_g": 19}}, ""
    monkeypatch.setattr(ov, "analyze_photo", fake_photo)
    monkeypatch.setattr(ov, "analyze_text", fake_text)
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "get_file_bytes", lambda fid, max_bytes=0: b"jpeg-bytes")
    return {"allowed": allowed, "seen": seen, **growth}


def _answer_text(calls):
    m, payload = [c for c in calls if c[0] == "answerGuestQuery"][-1]
    assert payload["guest_query_id"] == "gq1"
    return payload["result"]["input_message_content"]["message_text"], payload["result"]


def test_guest_photo_estimate(guest_env):
    upd = _guest_update(photo=[{"file_id": "s", "width": 90, "height": 90},
                               {"file_id": "big", "width": 800, "height": 600, "file_size": 1000}])
    assert guest.answer_guest(None, "gq1", FRIEND, upd["guest_message"], "uk") == "photo"
    text, result = _answer_text(guest_env["calls"])
    assert "320" in text and "Борщ" in text  # noqa: i18n
    assert guest_env["seen"]["photo"] == (b"jpeg-bytes", "Ukrainian")
    assert result["reply_markup"]["inline_keyboard"][0][0]["url"].endswith("?start=guest")


def test_guest_photo_from_reply_unavailable(guest_env, monkeypatch):
    import lib.telegram_helpers as th

    def boom(fid, max_bytes=0):
        raise th.TelegramFileError("getFile failed")
    monkeypatch.setattr(th, "get_file_bytes", boom)
    upd = _guest_update(reply={"photo": [{"file_id": "x", "width": 10, "height": 10}]})
    assert guest.answer_guest(None, "gq1", FRIEND, upd["guest_message"], "uk") == "photo_unavailable"
    text, _ = _answer_text(guest_env["calls"])
    assert text == guest.t("growth_j.guest_photo_in_dm", locale="uk")


def test_guest_text_from_reply_and_help(guest_env):
    upd = _guest_update(text="@KusWise_bot", reply={"text": "2 eggs omelette"})
    assert guest.answer_guest(None, "gq1", FRIEND, upd["guest_message"], "en") == "text"
    assert guest_env["seen"]["text"] == "2 eggs omelette"
    assert "250" in _answer_text(guest_env["calls"])[0]
    upd = _guest_update(text="@kuswise_bot")
    assert guest.answer_guest(None, "gq1", FRIEND, upd["guest_message"], "en") == "help"


def test_guest_quota_refused(guest_env):
    guest_env["allowed"]["v"] = False
    upd = _guest_update(text="@kuswise_bot pizza")
    assert guest.answer_guest(None, "gq1", FRIEND, upd["guest_message"], "uk") == "quota"
    assert "text" not in guest_env["seen"]


def test_guest_ignores_bots_flag_off_and_other_updates(guest_env, monkeypatch):
    called = []
    monkeypatch.setattr(guest, "answer_guest", lambda *a, **k: called.append(a))
    assert guest.handle_update({"message": {}}) is False
    assert guest.handle_update(_guest_update(caller={"id": 9, "is_bot": True})) is True
    monkeypatch.setenv("FEATURES", "growth=off")
    assert guest.handle_update(_guest_update()) is True
    assert called == []


def test_guest_quota_action_registered():
    from lib import quotas
    from lib.config import COST_RATES
    for tier in ("legacy", "free", "premium"):
        assert quotas.TIER_LIMITS[tier]["guest_query"] > 0
    assert "guest_query" in quotas.EXPENSIVE_ACTIONS
    assert "guest_query" in COST_RATES


# ---------------------------------------------------------------------------
# Webhook wiring (stream J blocks only)
# ---------------------------------------------------------------------------

def test_webhook_routes_guest_before_private_chat_gate(monkeypatch):
    import api.webhook as wh
    seen = []
    monkeypatch.setattr(wh._guest, "handle_update", lambda upd: seen.append(upd) or True)
    monkeypatch.setattr(wh, "get_conn", lambda: (_ for _ in ()).throw(AssertionError("no DB")))
    wh.process_update(_guest_update())
    assert len(seen) == 1
    src = _src("api", "webhook.py")
    body = src[src.index("def process_update"):]
    assert body.index('"guest_message" in update') < body.index("is_private_chat(update)")


def test_webhook_referral_start_and_prefixes():
    src = _src("api", "webhook.py")
    assert "_referrals.attach(conn, user_id, source, profile, via=\"start\")" in src
    assert 'data.startswith("ref:")' in src and 'data.startswith("shr:")' in src
    for data in ("ref:show", "shr:week"):
        assert len(data.encode()) <= 64


def test_set_webhook_allows_guest_message():
    src = _src("scripts", "set_webhook.py")
    block = src[src.index("ALLOWED_UPDATES = ["):].split("]", 1)[0]
    assert '"guest_message"' in block


# ---------------------------------------------------------------------------
# Dashboard: language, history window, growth layer
# ---------------------------------------------------------------------------

from api import dashboard as dash  # noqa: E402


def test_dashboard_language_from_init_data():
    assert dash._locale_from_init_user({"language_code": "uk"}, "en") == "uk"
    assert dash._locale_from_init_user({"language_code": "ru-RU"}, "en") == "uk"
    assert dash._locale_from_init_user({"language_code": "de"}, "uk") == "en"
    assert dash._locale_from_init_user({}, "uk") == "uk"
    boot = dash._render_bootstrap("n", "en", auto_lang=True, tab="streak")
    assert "if (true)" in boot and "var TAB = 'streak'" in boot
    assert '"uk"' in boot and '"en"' in boot  # both label sets embedded
    assert "if (false)" in dash._render_bootstrap("n", "uk")
    assert "var TAB = 'abc'" in dash._render_bootstrap("n", "uk", tab="a<b>c")


def test_dashboard_start_param_is_sanitised():
    assert dash._start_param("user=%7B%7D&start_param=ref_abc23def&hash=x") == "ref_abc23def"
    assert dash._start_param("start_param=%3Cscript%3E") == "script"
    assert dash._start_param("") == ""


def test_history_policy(monkeypatch):
    from lib import billing
    monkeypatch.setattr(billing, "is_premium", lambda conn, uid: uid == 7)
    monkeypatch.setenv("FEATURES", "")
    assert dash._history_policy(None, 1) == (dash.HISTORY_MAX_DAYS, 0)
    monkeypatch.setenv("FEATURES", "growth=on")  # billing off: legacy
    assert dash._history_policy(None, 1) == (dash.HISTORY_MAX_DAYS, 0)
    monkeypatch.setenv("FEATURES", "growth=on,billing=on")
    assert dash._history_policy(None, 1) == (dash.HISTORY_MAX_DAYS, dash.FREE_HISTORY_DAYS)
    assert dash._history_policy(None, 7) == (dash.PREMIUM_HISTORY_DAYS, 0)
    assert dash.FREE_HISTORY_DAYS == 14
    today = "2027-03-20"
    assert not dash._day_is_locked("2027-03-07", 14, today)   # 13 days ago: visible
    assert dash._day_is_locked("2027-03-06", 14, today)       # 14 days ago: locked
    assert not dash._day_is_locked("2020-01-01", 0, today)


def _growth_data(**over):
    g = {
        "labels": dash._growth_labels("uk"), "tg_premium": True,
        "premium": {"active": False, "text": "free", "manage": "", "terms_accepted": False,
                    "terms_text": "terms", "plans": [{"plan": "m", "label": "250"}]},
        "lock_days": 14, "streak": 4, "streak_days": "дні",  # noqa: i18n
        "home_min_streak": 3, "emoji": {"show": True, "on": False},
        "referral": {"link": "https://t.me/x?start=ref_abcdefgh", "share_url": "https://t.me/share/url?url=x",
                     "invited": 0, "rewarded": 0, "body": "b", "stats": ""},
        "start_tab": "profile", "start_anchor": "gPremiumCard",
    }
    g.update(over)
    return {"user": {"first_name": "A"}, "today": "2027-03-20", "selected_date": "2027-03-20",
            "history_max_days": 90, "history_lock_days": 14, "preload_days": 30,
            "profile": {"goals": {}}, "targets": {}, "today_blob": {"log": {}, "meals": []},
            "history": {}, "adherence": None, "weight_history": [], "growth": g}


def test_dashboard_renders_growth_layer_only_with_flag(monkeypatch):
    monkeypatch.setattr(dash, "_load_initial_data", lambda user, locale="en", start="": _growth_data())
    on = dash._render_dashboard({"id": 1}, nonce="N1", locale="uk")
    for marker in ('id="gPremiumCard"', 'id="gLocked"', 'id="gShareChat"', "TG.openInvoice",
                   "TG.shareMessage", "TG.shareToStory", "TG.requestEmojiStatusAccess",
                   "TG.addToHomeScreen", "TG.checkHomeScreenStatus"):
        assert marker in on, marker
    assert not re.search(r"__[A-Z_]+__", on.replace("__data__", "")), "placeholder left"
    assert on.count('<script nonce="N1">') == 2
    data = _growth_data()
    data["growth"] = None
    monkeypatch.setattr(dash, "_load_initial_data", lambda user, locale="en", start="": data)
    off = dash._render_dashboard({"id": 1}, nonce="N1", locale="uk")
    assert "gPremiumCard" not in off and "TG.openInvoice" not in off
    assert not re.search(r"__[A-Z_]+__", off.replace("__data__", ""))


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_dashboard_scripts_parse(monkeypatch, tmp_path):
    monkeypatch.setattr(dash, "_load_initial_data", lambda user, locale="en", start="": _growth_data())
    html = dash._render_dashboard({"id": 1}, nonce="N1", locale="uk")
    pages = [html, dash._render_bootstrap("n", "uk", auto_lang=True)]
    for i, page in enumerate(pages):
        for j, script in enumerate(re.findall(r"<script nonce=\"[^\"]+\">(.*?)</script>", page, re.S)):
            f = tmp_path / f"s{i}_{j}.js"
            f.write_text(script, encoding="utf-8")
            r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
            assert r.returncode == 0, r.stderr


class _Conn:
    def close(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def dash_env(growth, monkeypatch):
    monkeypatch.setattr(dash, "get_conn", lambda: _Conn())
    monkeypatch.setattr(dash, "init_db", lambda conn: None)
    monkeypatch.setattr(dash, "get_profile", lambda conn, uid: {"lang": "uk", "timezone": "Europe/Kyiv"})
    from lib import billing
    state = {"terms": False, "renewing": False, "half": True, "links": []}
    monkeypatch.setattr(billing, "terms_accepted", lambda conn, uid: state["terms"])
    monkeypatch.setattr(billing, "accept_terms", lambda conn, uid: state.update(terms=True))
    monkeypatch.setattr(billing, "premium_status", lambda conn, uid: {
        "active": state["renewing"], "until": T0, "source": "payment", "in_grace": False,
        "subscription": {"state": "active", "expires_at": T0 + timedelta(days=9)} if state["renewing"] else None})
    monkeypatch.setattr(billing, "half_price_eligible", lambda conn, uid: state["half"])
    monkeypatch.setattr(billing, "create_invoice_link",
                        lambda plan, uid, title, description, label: state["links"].append((plan, title)) or f"https://t.me/$inv{plan}")
    monkeypatch.setattr(share, "week_stats", lambda conn, uid, today: {"streak": 4, "days_logged": 5, "meals": 9})
    from lib import quotas
    monkeypatch.setattr(quotas, "consume", lambda conn, uid, a: quotas.QuotaResult(True, "ok", "free", 3, 1))
    monkeypatch.setenv("VERCEL_URL", "kuswise-bot.vercel.app")
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "VERCEL_URL", "kuswise-bot.vercel.app")
    return state


def test_growth_actions_need_flag(dash_env, monkeypatch):
    monkeypatch.setenv("FEATURES", "billing=on")
    code, body = dash._growth_action("g_premium", {"id": 5}, {}, "uk", "")
    assert code == 403 and body["error"] == "unavailable"


def test_invoice_from_mini_app_terms_first(dash_env):
    user = {"id": 5}
    code, body = dash._growth_action("g_invoice", user, {"plan": ["m"]}, "uk", "")
    assert (code, body) == (200, {"ok": False, "error": "terms"})
    assert dash._growth_action("g_terms", user, {}, "uk", "")[1] == {"ok": True}
    code, body = dash._growth_action("g_invoice", user, {"plan": ["m"]}, "uk", "")
    assert code == 200 and body == {"ok": True, "link": "https://t.me/$invm"}
    assert dash._growth_action("g_invoice", user, {"plan": ["zz"]}, "uk", "")[0] == 400
    dash_env["renewing"] = True
    assert dash._growth_action("g_invoice", user, {"plan": ["m"]}, "uk", "")[1]["error"] == "already"
    dash_env["half"] = False
    assert dash._growth_action("g_invoice", user, {"plan": ["h"]}, "uk", "")[1]["error"] == "half_used"


def test_premium_blob_texts(dash_env):
    p = dash._premium_blob(None, 5, {"lang": "uk"}, "uk")
    assert p["active"] is False and "14" in p["text"]
    assert [x["plan"] for x in p["plans"]] == ["m", "y", "h"]
    dash_env["renewing"] = True
    p = dash._premium_blob(None, 5, {"lang": "uk"}, "uk")
    assert p["plans"] == [] and p["manage"]


def test_share_actions(dash_env, growth):
    code, body = dash._growth_action("g_share", {"id": 5}, {"kind": ["story"]}, "uk", "")
    assert code == 200 and body["url"].startswith("https://kuswise-bot.vercel.app/api/dashboard?img=")
    tok = body["url"].split("img=", 1)[1]
    assert share.verify_token(tok) == {"user_id": 5, "kind": "story", "locale": "uk"}
    assert body["link"].startswith("https://t.me/") and len(body["text"]) <= 200
    code, body = dash._growth_action("g_share", {"id": 5}, {"kind": ["card"]}, "uk", "")
    assert (code, body) == (200, {"ok": True, "id": "prep1"})


def test_emoji_action_requires_telegram_premium(dash_env, monkeypatch):
    monkeypatch.setenv("STREAK_EMOJI_IDS", "1:111")
    monkeypatch.setattr("lib.database.get_streak", lambda conn, uid: None)
    code, body = dash._growth_action("g_emoji_on", {"id": 5, "is_premium": False}, {}, "uk", "")
    assert code == 403
    code, body = dash._growth_action("g_emoji_on", {"id": 5, "is_premium": True}, {}, "uk", "")
    assert code == 200 and body["reason"] == "cleared"  # streak 0 → no status yet


def test_growth_blob(dash_env, monkeypatch):
    monkeypatch.setenv("STREAK_EMOJI_IDS", "1:111")
    g = dash._growth_blob(None, {"id": INVITER, "is_premium": True}, {"lang": "uk"}, "uk",
                          "invite", None, 14)
    assert g["start_tab"] == "profile" and g["start_anchor"] == "gInviteCard"
    assert g["emoji"] == {"show": True, "on": False}
    assert g["referral"]["link"].startswith("https://t.me/")
    assert g["premium"]["plans"]
    json.dumps(g)  # JSON-safe


def test_preview_uses_branch_alias_for_miniapp_urls(monkeypatch):
    """Staging: the menu button must point at the branch alias, not at one
    deployment, or it opens an old build after the next push. Production
    keeps VERCEL_URL."""
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "VERCEL_URL", "kuswise-abc123-team.vercel.app")
    monkeypatch.setenv("VERCEL_BRANCH_URL", "kuswise-bot-git-staging-team.vercel.app")
    monkeypatch.setenv("VERCEL_ENV", "preview")
    assert th._dashboard_url("uk").startswith("https://kuswise-bot-git-staging-team.vercel.app/")
    monkeypatch.setenv("VERCEL_ENV", "production")
    assert th._dashboard_url("uk").startswith("https://kuswise-abc123-team.vercel.app/")
