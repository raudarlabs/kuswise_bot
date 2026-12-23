"""POST /api/app, the actions of lib/app_api_more.py, on a throwaway local
Postgres (see scripts/e2e_smoke.py).

Creates a user through the bot itself, then calls barcode_*, menu_*,
report_*, patterns and referral_get over HTTP with a signed
``Authorization: tma <initData>``. Telegram, OpenAI and Open Food Facts are
faked. Until ``lib.app_api`` registers these actions itself, they are merged
into its ``ACTIONS`` here.
Usage: .venv/bin/python scripts/e2e_app_api_more.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e2e_miniapp as m  # noqa: E402  (imports e2e_smoke: env, fake Telegram/OpenAI)
import e2e_smoke as e  # noqa: E402

import lib.app_api  # noqa: E402
import lib.app_api_more  # noqa: E402

lib.app_api.ACTIONS.update(lib.app_api_more.ACTIONS)

FAIL: list[str] = []

# ---- Open Food Facts: one known product, everything else is a miss
EAN = "4820000000001"
OFF_PRODUCT = {
    "product_name": "Greek yogurt 2%", "brands": "Halychyna, Other", "serving_size": "140 g",
    "nutriments": {"energy-kcal_100g": 66, "proteins_100g": 8.5, "carbohydrates_100g": 3.9,
                   "fat_100g": 2, "sugars_100g": 3.9, "fiber_100g": 0},
}
OFF_CALLS: list[str] = []
_smoke_get = e.httpx.get


def _off_get(self_or_url, url=None, **kw):
    target = str(url if url is not None else self_or_url)
    if "openfoodfacts.org" in target:
        OFF_CALLS.append(target)
        if f"/product/{EAN}.json" in target:
            return e._Resp({"status": 1, "product": OFF_PRODUCT})
        return e._Resp({"status": 0})
    return _smoke_get(self_or_url, url, **kw)


e.httpx.get = _off_get
e.httpx.Client.get = _off_get

# ---- the menu reader: the real analyze_menu, a fake model answer
MENU_DISHES = {"dishes": [
    {"name": "Chicken salad", "calories": 420, "protein_g": 34, "carbs_g": 18, "fat_g": 22,
     "confidence": 0.9, "portion_note": "dressing on the side",
     "allergen_flags": [{"allergen": "peanut", "confidence": "high"}]},
    {"name": "Carbonara", "calories": 780, "protein_g": 26, "carbs_g": 82, "fat_g": 38,
     "confidence": 0.8, "portion_note": ""},
]}
MENU_PROMPTS: list[str] = []
_smoke_create = e._Completions.create


def _create(self, **kw):
    system = next((x.get("content") for x in kw.get("messages") or []
                   if isinstance(x, dict) and x.get("role") == "system"), "") or ""
    if isinstance(system, str) and system.startswith("You are reading one or more photos of a restaurant"):
        MENU_PROMPTS.append(system)
        return e._Completion(json.dumps(MENU_DISHES))
    return _smoke_create(self, **kw)


e._Completions.create = _create


def call(base: str, auth: str | None, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(base + "/", data=json.dumps(payload).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def check(label: str, got: tuple[int, dict], want: int = 200, pred=None) -> dict:
    code, body = got
    try:
        ok = code == want and (pred is None or bool(pred(body)))
    except Exception as exc:
        ok = False
        body = {**body, "_pred_error": repr(exc)}
    if not ok:
        FAIL.append(label)
    print(f"{'ok ' if ok else 'BAD'} {label}: {code} {json.dumps(body, ensure_ascii=False)[:170]}")
    return body


def _jpeg() -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (800, 1100), (240, 235, 220)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


def _db(fn):
    from lib.database import get_conn
    c = get_conn()
    try:
        return fn(c)
    finally:
        c.close()


def _quota_used(action: str) -> int:
    def q(c):
        with c.cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(count), 0) FROM usage_quota WHERE user_id = %s "
                        "AND action IN (%s, 'meal_analysis')", (e.UID, action))
            return int(cur.fetchone()[0])
    try:
        return _db(q)
    except Exception:
        return -1


def main():
    from api import app as app_http
    from api import report as report_http
    from lib.database import get_conn, init_db
    c = get_conn()
    init_db(c)
    c.close()
    e.text("/start")
    for meal in ("борщ з хлібом",):  # noqa: i18n
        e.text(meal)
        for data, mid in e.buttons_since(0)[:8]:
            if "purp" in data or "skip" in data:
                e.press(data, mid)
    base = m.serve(app_http)
    auth = "tma " + m.init_data(e.UID)
    sent_before = len(e.SENT)

    me = check("me", call(base, auth, {"action": "me"}), pred=lambda b: b["user"]["id"] == e.UID)
    today = me.get("today")
    premium = bool((me.get("premium") or {}).get("active"))
    print(f"   (premium/trial active: {premium})")

    # ---------------------------------------------------------- barcode --
    check("barcode_lookup bad ean -> 400", call(base, auth, {"action": "barcode_lookup", "ean": "12ab"}), 400)
    check("barcode_lookup 7 digits -> 400", call(base, auth, {"action": "barcode_lookup", "ean": "1234567"}), 400)
    used = _quota_used("barcode")
    check("barcode_lookup", call(base, auth, {"action": "barcode_lookup", "ean": EAN}),
          pred=lambda b: b["product"] == {"ean": EAN, "name": "Greek yogurt 2%", "brand": "Halychyna",
                                          "kcal_100g": 66, "protein_100g": 8.5, "carbs_100g": 3.9,
                                          "fat_100g": 2, "serving_g": 140, "unit": "g", "source": "off",
                                          "pack_g": None, "drink": False, "last_g": None})
    check("barcode_lookup GTIN-14", call(base, auth, {"action": "barcode_lookup", "ean": "0" + EAN}),
          pred=lambda b: b["product"]["ean"] == EAN)
    check("barcode_lookup unknown -> 404", call(base, auth, {"action": "barcode_lookup", "ean": "4820000000000"}),
          404, pred=lambda b: b["error"] == "not_found" and b["message"])
    check("barcode_log grams 0 -> 400", call(base, auth, {"action": "barcode_log", "ean": EAN, "grams": 0}), 400)
    check("barcode_log grams 2001 -> 400",
          call(base, auth, {"action": "barcode_log", "ean": EAN, "grams": 2001}), 400)
    bar = check("barcode_log 140 g", call(base, auth, {"action": "barcode_log", "ean": EAN, "grams": 140}),
                pred=lambda b: b["id"] and b["kcal"] == 92 and b["protein"] == 12 and b["date"] == today
                and b["type"] in ("breakfast", "lunch", "dinner", "snack") and "items" in b
                and "Halychyna Greek yogurt 2%" in b["name"])
    check("barcode_log unknown -> 404",
          call(base, auth, {"action": "barcode_log", "ean": "4820000000000", "grams": 100}), 404)
    check("day lists the barcode meal", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: any(x["id"] == bar.get("id") and x["kcal"] == 92 for x in b["meals"]))
    check("meal_get of the barcode meal", call(base, auth, {"action": "meal_get", "id": bar.get("id")}),
          pred=lambda b: b["meal"]["portion"].startswith("140") and b["meal"]["name"] == "Halychyna Greek yogurt 2%")
    after = _quota_used("barcode")
    check("barcode quota: one unit per Open Food Facts request",
          (200 if after - used == 5 and len(OFF_CALLS) == 5 else 500,
           {"before": used, "after": after, "off_requests": len(OFF_CALLS)}))
    check("streak after the barcode meal", call(base, auth, {"action": "me"}),
          pred=lambda b: b["streak"]["days"] >= 1)

    # ------------------------------------------------------------- menu --
    def grant(c):
        from lib import privacy
        from lib.database import set_health_allergens
        privacy.grant_health_consent(c, e.UID)
        set_health_allergens(c, e.UID, ["peanut"])
        c.commit()
    check("menu_read not an image -> 400",
          call(base, auth, {"action": "menu_read", "photo": base64.b64encode(b"hello").decode()}), 400)
    menu = call(base, auth, {"action": "menu_read", "photo": _jpeg()})
    if not premium:
        check("menu_read free -> premium_required", menu, 403,
              pred=lambda b: b["error"] == "premium_required" and b["message"])
    else:
        check("menu_read", menu, pred=lambda b: b["dishes"][0] == {
            "name": "Chicken salad", "kcal": 420, "protein": 34, "carbs": 18, "fat": 22,
            "note": "dressing on the side", "allergens": ["peanut"], "confidence": 0.9}
            and b["dishes"][1]["note"] == "")
        check("menu prompt has no allergens before consent",
              (200 if MENU_PROMPTS and "USER ALLERGIES" not in MENU_PROMPTS[-1] else 500, {}))
        _db(grant)
        call(base, auth, {"action": "menu_read", "photo": _jpeg()})
        check("menu prompt asks for the user's allergen after consent",
              (200 if "id=peanut" in MENU_PROMPTS[-1] else 500, {}))
    dish = (menu[1].get("dishes") or [None])[0] or {
        "name": "Chicken salad", "kcal": 420, "protein": 34, "carbs": 18, "fat": 22,
        "note": "dressing on the side", "allergens": ["peanut"], "confidence": 0.9}
    check("menu_log bad dish -> 400", call(base, auth, {"action": "menu_log", "dish": {"name": ""}}), 400)
    check("menu_log 6000 kcal -> 400",
          call(base, auth, {"action": "menu_log", "dish": {"name": "Feast", "kcal": 6000}}), 400)
    logged = check("menu_log", call(base, auth, {"action": "menu_log", "dish": dish}),
                   pred=lambda b: b["name"] == "Chicken salad" and b["kcal"] == 420 and b["protein"] == 34
                   and b["portion"] == "dressing on the side" and b["date"] == today)
    check("menu_log mock-shaped dish", call(base, auth, {"action": "menu_log", "dish": {
        "name": "Carbonara", "kcal": 780, "protein": 26, "carbs": 82, "fat": 38, "note": ""}}),
        pred=lambda b: b["kcal"] == 780 and b["portion"])
    check("day lists the menu meal", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: any(x["id"] == logged.get("id") for x in b["meals"]))

    # ---------------------------------------------------------- reports --
    def revoke_consent(c):
        from lib import privacy
        privacy.set_consent(c, e.UID, privacy.STATUS_REVOKED)
        c.commit()
    _db(revoke_consent)
    lst = check("report_list empty", call(base, auth, {"action": "report_list"}),
                pred=lambda b: b["links"] == [] and b["max"] == 10
                and b["periods"] == ([7, 14, 28, 90] if premium else [7]))
    periods = lst.get("periods") or [7]
    check("report_create bad kind", call(base, auth, {"action": "report_create", "kind": "boss", "days": 7}),
          pred=lambda b: b == {"status": "bad_kind"})
    check("report_create bad period", call(base, auth, {"action": "report_create", "kind": "coach", "days": 5}),
          pred=lambda b: b == {"status": "bad_period"})
    if not premium:
        check("report_create 28 days free -> bad_period",
              call(base, auth, {"action": "report_create", "kind": "coach", "days": 28}),
              pred=lambda b: b == {"status": "bad_period"})
    check("report_create doctor without consent",
          call(base, auth, {"action": "report_create", "kind": "doctor", "days": periods[-1]}),
          pred=lambda b: b == {"status": "no_consent"})
    made = check("report_create coach", call(base, auth, {"action": "report_create", "kind": "coach",
                                                          "days": periods[-1]}),
                 pred=lambda b: b["status"] == "ok" and "/api/report?t=" in b["url"]
                 and b["link"]["kind"] == "coach" and b["link"]["date_to"] == today
                 and b["link"]["expires_at"].endswith("Z") and b["link"]["views"] == 0)
    rep = m.serve(report_http)
    url = made.get("url") or ""
    st, html = m.call(rep, "GET", "/api/report?" + url.split("?", 1)[-1])
    check("report page opens", (st, {}), pred=lambda _: "<html" in html.lower())
    check("report_list shows the link and its view",
          call(base, auth, {"action": "report_list"}),
          pred=lambda b: len(b["links"]) == 1 and b["links"][0]["id"] == made["link"]["id"]
          and b["links"][0]["views"] == 1)
    _db(grant)
    check("report_create doctor with consent",
          call(base, auth, {"action": "report_create", "kind": "doctor", "days": periods[0]}),
          pred=lambda b: b["status"] == "ok" and b["link"]["kind"] == "doctor")
    for _ in range(8):
        call(base, auth, {"action": "report_create", "kind": "coach", "days": periods[0]})
    check("report_create the 11th -> too_many",
          call(base, auth, {"action": "report_create", "kind": "coach", "days": periods[0]}),
          pred=lambda b: b == {"status": "too_many"})
    lid = made.get("link", {}).get("id")
    check("fractional report id rejected", call(base, auth, {"action": "report_revoke", "id": lid + 0.8}), 400)
    check("report_revoke", call(base, auth, {"action": "report_revoke", "id": lid}),
          pred=lambda b: b == {"ok": True})
    check("report_revoke again -> 404", call(base, auth, {"action": "report_revoke", "id": lid}), 404)
    check("report_revoke someone else's -> 404",
          call(base, auth, {"action": "report_revoke", "id": 99999999}), 404)
    check("report_list after revoke", call(base, auth, {"action": "report_list"}),
          pred=lambda b: len(b["links"]) == 9 and all(x["id"] != lid for x in b["links"]))
    st, html = m.call(rep, "GET", "/api/report?" + url.split("?", 1)[-1])
    check("revoked report page -> 404", (st, {}), 404)

    # --------------------------------------------------------- patterns --
    _db(revoke_consent)
    pat = call(base, auth, {"action": "patterns"})
    if premium:
        check("patterns without consent", pat,
              pred=lambda b: b["status"] == "no_consent" and b["text"] and "<" not in b["text"])
        _db(grant)
        check("patterns need data", call(base, auth, {"action": "patterns"}),
              pred=lambda b: b["status"] == "need_data" and b["text"])
    else:
        check("patterns free -> premium_required", pat, 403,
              pred=lambda b: b["error"] == "premium_required" and b["message"])

    # --------------------------------------------------------- referral --
    ref = check("referral_get", call(base, auth, {"action": "referral_get"}),
                pred=lambda b: b["link"].startswith("https://t.me/kuswise_test_bot?start=ref_")
                and b["invited"] == 0 and b["pending"] == 0 and b["bonus_days"] == 7 and b["min_days"] == 2)
    check("referral_get is stable", call(base, auth, {"action": "referral_get"}),
          pred=lambda b: b["link"] == ref.get("link"))
    chat = [x["method"] for x in e.SENT[sent_before:] if x["method"].startswith("send")]
    check("app actions send nothing to the chat", (200 if not chat else 500, {"sent": chat}))
    friend = 777555
    e.text("/start " + ref.get("link", "").rsplit("start=", 1)[-1], uid=friend)
    check("referral_get counts the friend", call(base, auth, {"action": "referral_get"}),
          pred=lambda b: b["invited"] == 1 and b["pending"] == 1 and b["rewarded"] == 0)

    # ------------------------------------------------------- flags off --
    os.environ["FEATURES"] = os.environ["FEATURES"].replace("insights=on", "insights=off").replace(
        "growth=on", "growth=off")
    for action, body in (("report_list", {}), ("report_create", {"kind": "coach", "days": 7}),
                         ("report_revoke", {"id": 1}), ("patterns", {}), ("referral_get", {})):
        check(f"{action} flag off -> 403", call(base, auth, {"action": action, **body}), 403,
              pred=lambda b: b["error"] == "unavailable")
    os.environ["FEATURES"] = os.environ["FEATURES"].replace("insights=off", "insights=on").replace(
        "growth=off", "growth=on")

    print(f"\nOpen Food Facts requests: {len(OFF_CALLS)}, menu model calls: {len(MENU_PROMPTS)}")
    print(f"backend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err["event"], (err.get("error") or "")[:200])
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
