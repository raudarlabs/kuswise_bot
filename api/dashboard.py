"""Telegram Mini App: read-only per-user dashboard.

Served at /api/dashboard. Opened from the bot's reply-keyboard "Dashboard" button.
Telegram passes signed `initData` which this handler verifies via HMAC-SHA256.

Layout: bottom-nav with 3 tabs (Overview / Meals / Profile), day spinner at the
top for picking a historical date. The page follows Telegram's current theme
(dark or light) via Telegram.WebApp.themeParams.
"""
import html
import json
import os
import secrets
import sys
import traceback
import urllib.parse
from datetime import datetime, timedelta, date as _date
from http.server import BaseHTTPRequestHandler
from typing import Optional

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.config import (
    LOCAL_TZ,
    TELEGRAM_BOT_USERNAME,
    macro_gram_targets,
    macro_gram_targets_from_profile,
)
from lib.database import (
    get_conn,
    init_db,
    get_profile,
    get_log_for_date,
    get_meals_for_day,
    get_water_for_date,
    get_water_target,
    get_history,
    get_adherence_stats,
    get_streak,
    get_weight_history,
    get_latest_recommendation,
)
from lib.log import setup_sentry, http_handler, error
from lib import targets as targets_mod  # training-day norm
from lib import flags
from lib import quotas  # stream C: share_recap limit (FIX_PLAN 2.5)
from lib.initdata import verify_init_data  # FIX_PLAN 2.8: one implementation
from lib.i18n import t as _i18n_t
from lib.i18n.plurals import pluralize


# F-2b Chunk 7: keys whose values get serialized into the dashboard JS so the
# inline script can render dynamic strings (banners, calories summary, plurals)
# in the user's locale. Static labels (h1 / h2 / button text) interpolate
# into HTML server-side via __LABEL_FOO__ placeholders.
_DASHBOARD_JS_KEYS = (
    "dash.water_units", "dash.cal_subtitle", "dash.cal_remaining_unit",
    "dash.macro_protein", "dash.macro_carbs", "dash.macro_fat",
    "dash.share_status_preparing", "dash.share_status_sent",
    "dash.share_status_failed", "dash.share_status_network",
    "dash.dow_mon", "dash.dow_tue", "dash.dow_wed", "dash.dow_thu",
    "dash.dow_fri", "dash.dow_sat", "dash.dow_sun",
    "dash.month_jan", "dash.month_feb", "dash.month_mar", "dash.month_apr",
    "dash.month_may", "dash.month_jun", "dash.month_jul", "dash.month_aug",
    "dash.month_sep", "dash.month_oct", "dash.month_nov", "dash.month_dec",
    "dash.today_label",
    "dash.summary_empty_today", "dash.summary_empty_other",
    "dash.summary_cal_over", "dash.summary_cal_ok", "dash.summary_cal_under",
    "dash.summary_under_today_tail", "dash.summary_cal_low",
    "dash.summary_macro_low", "dash.summary_macro_high",
    "dash.macro_proteins", "dash.macro_carbs_g", "dash.macro_fats",
    "dash.summary_meals_water",
    "dash.meal_breakfast", "dash.meal_lunch", "dash.meal_dinner",
    "dash.meal_snack", "dash.meal_other",
    "dash.meals_pct_of_goal", "dash.meals_summary_kcal_of",
    "dash.meal_empty_other",
    "dash.profile_field_name", "dash.profile_field_age",
    "dash.profile_field_age_unit", "dash.profile_field_sex",
    "dash.profile_field_weight", "dash.profile_field_height",
    "dash.profile_field_gym", "dash.profile_field_goal",
    "dash.profile_target_weight", "dash.profile_target_done",
    "dash.profile_target_togo", "dash.profile_target_plain",
    "dash.profile_weekly_delta", "dash.profile_weekly_delta_v",
    "dash.profile_projection", "dash.profile_projection_weeks",
    "dash.profile_status_ahead", "dash.profile_status_on_track",
    "dash.profile_status_behind", "dash.profile_pace",
    "dash.profile_pace_actual",
    "dash.targets_calories", "dash.targets_protein", "dash.targets_carbs",
    "dash.targets_fat", "dash.targets_water",
    "dash.avg_empty", "dash.adherence_empty", "dash.avg_subtitle",
    "dash.streak_singular", "dash.streak_few", "dash.streak_many",
    "dash.unit_kcal", "dash.unit_g", "dash.unit_kg", "dash.unit_l",
    "dash.unit_cm",
    "dash.meal_macro_p", "dash.meal_macro_c", "dash.meal_macro_f",
    "dash.meal_macro_fi", "dash.meal_macro_su",
    "dash.coach_title_with_date", "dash.warn_chip", "dash.warn_detail_label",
    "dash.cal_bars_axis", "dash.weight_chart_empty",
)


def _build_js_labels(locale: str) -> str:
    """Serialize the JS-side labels dict as JSON ready to inject into the page."""
    labels = {}
    for key in _DASHBOARD_JS_KEYS:
        short = key.split(".", 1)[1]
        labels[short] = _i18n_t(key, locale=locale)
    return json.dumps(labels, ensure_ascii=False)


def _locale_from_request(path: str, form: dict | None = None) -> str:
    """Pick a supported locale from ?lang= query first, then form data, then en."""
    try:
        qs = urllib.parse.urlsplit(path).query
        params = urllib.parse.parse_qs(qs)
        candidate = (params.get("lang") or [""])[0].lower()
        if candidate in ("uk", "en"):
            return candidate
    except Exception:
        pass
    if form:
        try:
            candidate = (form.get("lang") or [""])[0].lower()
            if candidate in ("uk", "en"):
                return candidate
        except Exception:
            pass
    return "en"

setup_sentry("dashboard")


HISTORY_MAX_DAYS = 90              # how far back the day spinner is allowed
# Stream J (flags growth + billing): the free plan *shows* the last 14 days
# (older days stay in the spinner, locked, as the reason to upgrade);
# Premium shows the whole history (owner decision 2026-12-16). Nothing is
# deleted either way. Same 14 days as the assistant's window (stream H).
from lib.memory import FREE_WINDOW_DAYS as FREE_HISTORY_DAYS  # noqa: E402  one free-tier window for /ask (H) and the dashboard (J)
PREMIUM_HISTORY_DAYS = 3650
PRELOAD_DAYS = 30                  # aggregates sent with the initial render

# Static headers (CSP is built per-response so we can use a per-request nonce
# in place of 'unsafe-inline' for scripts).
_STATIC_SECURITY_HEADERS = [
    ("Strict-Transport-Security", "max-age=63072000; includeSubDomains"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    # L6: explicit Permissions-Policy denial — defense in depth alongside the
    # restrictive CSP. Telegram Mini Apps don't need any of these capabilities.
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), interest-cohort=()"),
    ("Cache-Control", "no-store, no-cache, must-revalidate, private, max-age=0"),
    ("CDN-Cache-Control", "no-store"),
    ("Vercel-CDN-Cache-Control", "no-store"),
    ("Surrogate-Control", "no-store"),
    ("Pragma", "no-cache"),
    ("Expires", "0"),
]


# Telegram's Mini App SDK — the only third-party script on the dashboard
# (FIX_PLAN 2.17). Not SRI-pinned: Telegram updates it in place and an old
# copy breaks Mini App methods; CSP allows exactly this file, not the whole
# of telegram.org.
TELEGRAM_SDK_URL = "https://telegram.org/js/telegram-web-app.js"
_FRAME_ANCESTORS = "frame-ancestors https://web.telegram.org https://t.me"


def _csp_with_nonce(nonce: str) -> str:
    """Per-request CSP. Inline scripts must carry the matching nonce attribute.
    External script-src is restricted to Telegram's SDK file.
    Inline styles still rely on 'unsafe-inline' — Mini App theming requires
    setting CSS custom properties dynamically, which 'unsafe-inline' enables.
    ``form-action 'self'``: the bootstrap page POSTs initData to itself;
    ``base-uri 'none'``: no injected <base> can re-point relative URLs."""
    return (
        "default-src 'none'; "
        "style-src 'self' 'unsafe-inline'; "
        f"script-src 'nonce-{nonce}' {TELEGRAM_SDK_URL}; "
        "img-src 'self' data:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        f"{_FRAME_ANCESTORS}"
    )


def _csp_no_script() -> str:
    """CSP for responses without inline scripts (JSON, the 401 page, share
    images). FIX_PLAN 2.17: it used to be the nonce CSP with the literal
    ``'nonce-none'`` — now no script may run at all."""
    return (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        "img-src 'self'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        f"{_FRAME_ANCESTORS}"
    )


def _new_nonce() -> str:
    return secrets.token_urlsafe(16)


def _verify_init_data(init_data: str) -> dict | None:
    """Validate Telegram WebApp initData. Returns parsed user dict on success.

    FIX_PLAN 2.8: one implementation for all Mini App endpoints —
    ``lib/initdata.py`` (1 h lifetime, integer ids, ALLOWED_USER_IDS)."""
    return verify_init_data(init_data)


def _esc(s) -> str:
    if s is None:
        return ""
    return html.escape(str(s), quote=True)


def _json_for_script(value) -> str:
    """Serialize for embedding inside a <script> tag.

    Script content is 'script data' — HTML entities are NOT decoded there,
    so we can't html-escape the JSON. Instead, unicode-escape the three chars
    that could break out of or confuse the tag: <, >, &. JSON parsers handle
    \\u00XX fine. This is the same trick Django's `json_script` filter uses.
    """
    s = json.dumps(value, ensure_ascii=False)
    return (
        s.replace("<", "\\u003c")
         .replace(">", "\\u003e")
         .replace("&", "\\u0026")
    )


def _today_str() -> str:
    return datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")


def _is_valid_date_in_range(date_str: str, max_days: int = HISTORY_MAX_DAYS) -> bool:
    try:
        d = _date.fromisoformat(date_str)
    except Exception:
        return False
    today = _date.fromisoformat(_today_str())
    # +1 day: "today" here is Kyiv time; a user east of Kyiv is already in
    # tomorrow (meals are dated by the user's own time zone, stream B).
    if d > today + timedelta(days=1):
        return False
    if (today - d).days > max_days:
        return False
    return True


def _history_policy(conn, user_id: int) -> tuple[int, int]:
    """(how far back the spinner goes, days visible before the lock; 0 =
    no lock). Legacy behaviour unless both ``growth`` and ``billing`` are on."""
    if not (flags.is_enabled("growth", user_id) and flags.is_enabled("billing", user_id)):
        return HISTORY_MAX_DAYS, 0
    from lib import billing
    if billing.is_premium(conn, user_id):
        return PREMIUM_HISTORY_DAYS, 0
    return HISTORY_MAX_DAYS, FREE_HISTORY_DAYS


def _day_is_locked(date_str: str, lock_days: int, today_str: str | None = None) -> bool:
    if not lock_days:
        return False
    try:
        d = _date.fromisoformat(date_str)
        today = _date.fromisoformat(today_str or _today_str())
    except ValueError:
        return False
    return (today - d).days >= lock_days


def _start_param(init_data: str) -> str:
    """``start_param`` of a ``t.me/<bot>?startapp=<x>`` launch. Read from
    the raw initData only after it passed the signature check, so it is
    signed by Telegram."""
    try:
        raw = dict(urllib.parse.parse_qsl(init_data or "")).get("start_param") or ""
    except Exception:
        return ""
    return "".join(c for c in raw if c.isalnum() or c in "_-")[:64]


def _normalize_log(log_dict: dict) -> dict:
    """Coerce the log dict from get_log_for_date() into JSON-safe numbers.

    REV #9: get_log_for_date renames the DB columns total_fiber_g / total_sugar_g
    to fiber / sugar on the dict, so we read those keys here. Adding total_*
    column names to .get() would silently coalesce to 0 for everyone.
    """
    return {
        "date": str(log_dict.get("date") or ""),
        "calories": round(log_dict.get("calories") or 0),
        "protein": round(log_dict.get("protein") or 0),
        "carbs": round(log_dict.get("carbs") or 0),
        "fat": round(log_dict.get("fat") or 0),
        "fiber": round(log_dict.get("fiber") or 0),
        "sugar": round(log_dict.get("sugar") or 0),
        "meal_count": int(log_dict.get("meal_count") or 0),
    }


def _meal_to_json(m: dict) -> dict:
    # allergen_warnings / crohn_warnings are stored as TEXT containing JSON
    # arrays; get_meals_for_day already json.loads them so by the time they
    # reach this helper they are Python lists.
    return {
        "id": m.get("id"),
        "meal_type": m.get("meal_type") or "",
        "description": m.get("description") or "",
        "calories": round(m.get("calories") or 0),
        "protein_g": round(m.get("protein_g") or 0),
        "carbs_g": round(m.get("carbs_g") or 0),
        "fat_g": round(m.get("fat_g") or 0),
        "fiber_g": round(m.get("fiber_g") or 0),
        "sugar_g": round(m.get("sugar_g") or 0),
        "allergen_warnings": list(m.get("allergen_warnings") or []),
        "crohn_warnings": list(m.get("crohn_warnings") or []),
    }


def _load_day_blob(conn, user_id: int, date_str: str) -> dict:
    log = get_log_for_date(conn, user_id, date_str)
    meals = [_meal_to_json(m) for m in get_meals_for_day(conn, user_id, date_str)]
    water_ml = int(get_water_for_date(conn, user_id, date_str) or 0)
    return {
        "date": date_str,
        "log": _normalize_log({**log, "date": date_str}),
        "meals": meals,
        "water_ml": water_ml,
    }


def _fiber_sugar_targets(profile: dict, cal_target: int) -> tuple[int, int]:
    """Per-user daily fiber goal and added-sugar cap.

    Fiber: 14 g per 1000 kcal (USDA Dietary Guidelines for Americans), clamped
    to 20–45 g. Sex-agnostic on purpose — scales naturally with the user's
    calorie target so men (typically higher target) end up around 28–38 g and
    women around 22–28 g.

    Sugar: AHA added-sugar caps — 25 g for females, 36 g for males. Defaults
    to 36 g (the more lenient bound) when sex is unset, so users don't get
    falsely flagged as "over" before completing their profile.
    """
    fiber = max(20, min(45, round(cal_target * 14 / 1000)))
    sex = (profile.get("sex") or "").lower()
    sugar = 25 if sex.startswith("f") else 36
    return int(fiber), int(sugar)


def _build_streak_line(streak: Optional[dict], locale: str) -> Optional[str]:
    """Pre-render the streak line server-side. Returns None to hide the row.

    Plurals are rendered server-side (Slavic 1/few/many) — JS has no plural
    helper, so we ship the finished string in `data.streak_line`.
    """
    if not streak:
        return None
    cur_n = int(streak.get("current_streak") or 0)
    best_n = int(streak.get("longest_streak") or 0)
    fr_n = int(streak.get("freeze_days_remaining") or 0)
    if cur_n < 1 and best_n < 1:
        return None

    day_s = _i18n_t("dash.day_w_singular", locale=locale)
    day_f = _i18n_t("dash.day_w_few", locale=locale)
    day_m = _i18n_t("dash.day_w_many", locale=locale)
    fr_s = _i18n_t("dash.freeze_w_singular", locale=locale)
    fr_f = _i18n_t("dash.freeze_w_few", locale=locale)
    fr_m = _i18n_t("dash.freeze_w_many", locale=locale)
    best_label = _i18n_t("dash.streak_best_label", locale=locale)

    cur_w = pluralize(cur_n, locale, day_s, day_f, day_m)
    best_w = pluralize(best_n, locale, day_s, day_f, day_m)
    fr_w = pluralize(fr_n, locale, fr_s, fr_f, fr_m)

    parts = [f"🔥 {cur_n} {cur_w}"]
    if best_n > cur_n:
        parts.append(f"🏆 {best_label} {best_n} {best_w}")
    if fr_n > 0:
        parts.append(f"❄️ {fr_n} {fr_w}")
    return " · ".join(parts)


def _dispatch_action(conn, user_id: int, action: str) -> None:
    # No mutating actions from the dashboard right now — water logging
    # lives in the bot only. Kept as a stub so the POST handler can call
    # it harmlessly and we have a single place to wire future actions.
    return


class handler(BaseHTTPRequestHandler):
    def _apply_security_headers(self, nonce: str | None = None):
        for name, value in _STATIC_SECURITY_HEADERS:
            self.send_header(name, value)
        # When a nonce is provided, the response embeds inline <script nonce=…>
        # blocks; otherwise emit a CSP that allows no scripts at all.
        self.send_header(
            "Content-Security-Policy",
            _csp_with_nonce(nonce) if nonce else _csp_no_script(),
        )

    def _send_html(self, code: int, body: str, nonce: str | None = None):
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self._apply_security_headers(nonce=nonce)
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, code: int, data: dict):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self._apply_security_headers()
        self.end_headers()
        self.wfile.write(payload)

    @http_handler("dashboard")
    def do_GET(self):
        try:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        except Exception:
            params = {}
        # Stream J (N27): the share card image Telegram fetches for
        # shareMessage / shareToStory. Signed, short-lived token.
        if params.get("img"):
            self._send_share_image((params.get("img") or [""])[0])
            return
        # Render in place so Telegram authentication survives old inline and
        # BotFather links. Only public tab names are forwarded to the router.
        env = os.getenv("VERCEL_ENV")
        mobile = env == "production" or (env == "preview" and os.getenv("VERCEL_GIT_COMMIT_REF") == "staging")
        if mobile and flags.mode("app_ui") == "on":
            self._send_mobile_app()
            return
        nonce = _new_nonce()
        locale = _locale_from_request(self.path)
        # Main Mini App (BotFather) has one URL for everyone, without
        # ?lang= — then the page picks the language from Telegram's
        # language_code (PLATFORM_CHECKS §9).
        auto_lang = not (params.get("lang") or [""])[0]
        tab = "".join(c for c in (params.get("tab") or [""])[0] if c.isalnum())[:16]
        self._send_html(200, _render_bootstrap(nonce=nonce, locale=locale,
                                               auto_lang=auto_lang, tab=tab), nonce=nonce)

    def _send_mobile_app(self):
        # Use the exported entry point so all chunk names stay in sync. Set
        # the router base before the deferred scripts run, keeping Telegram's
        # launch fragment in the browser. No second navigation or user input
        # is needed. The app API verifies Telegram initData on every request.
        with open(os.path.join(_ROOT, "public", "app", "index.html"), encoding="utf-8") as f:
            shell = f.read()
        nonce = _new_nonce()
        tab = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("tab", [""])[0]
        target = "/app/?tab=" + tab if tab in _START_TABS else "/app/"
        bootstrap = (
            f'<script nonce="{nonce}">'
            f'history.replaceState(history.state, "", {json.dumps(target)} + window.location.hash);'
            '</script>'
        )
        html_bytes = shell.replace("<head>", "<head>" + bootstrap, 1).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        for name, value in _STATIC_SECURITY_HEADERS:
            if name != "Permissions-Policy":
                self.send_header(name, value)
        self.send_header("Permissions-Policy", "camera=(self), microphone=(self), geolocation=()")
        self.send_header("Content-Security-Policy", (
            "default-src 'none'; base-uri 'none'; form-action 'self'; "
            f"script-src 'self' 'wasm-unsafe-eval' 'nonce-{nonce}' {TELEGRAM_SDK_URL}; "
            "style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
            "img-src 'self' data: blob:; media-src 'self' blob:; "
            f"connect-src 'self' blob: data:; {_FRAME_ANCESTORS}"
        ))
        self.end_headers()
        self.wfile.write(html_bytes)

    def _send_share_image(self, token: str) -> None:
        from lib import referrals, share
        from lib.datehelpers import today_str_user
        info = share.verify_token(token)
        if not info or not flags.is_enabled("growth", info["user_id"]):
            self.send_response(404)
            self.send_header("Content-Security-Policy", _csp_no_script())
            self.end_headers()
            return
        conn = get_conn()
        try:
            init_db(conn)
            profile = get_profile(conn, info["user_id"]) or {}
            stats = share.week_stats(conn, info["user_id"], today_str_user(profile))
            link = referrals.invite_link(referrals.code_for(conn, info["user_id"]))
            body = share.render_card(stats, info["locale"], info["kind"], invite_url=link)
        except Exception:
            print("share image error:", traceback.format_exc(), flush=True)
            self.send_response(500)
            self.end_headers()
            return
        finally:
            try:
                conn.close()
            except Exception:
                pass
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "cross-origin")
        self.send_header("Content-Security-Policy", _csp_no_script())
        self.end_headers()
        self.wfile.write(body)

    @http_handler("dashboard")
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 16 * 1024:
            self._send_html(400, "<h1>Bad request</h1>")
            return

        try:
            raw = self.rfile.read(length).decode("utf-8")
            form = urllib.parse.parse_qs(raw)
            init_data = (form.get("initData") or [""])[0]
            action = (form.get("action") or [""])[0]
            date_param = (form.get("date") or [""])[0]
        except Exception:
            self._send_html(400, "<h1>Bad request</h1>")
            return

        # F-2b Chunk 7: URL-derived locale is just a hint for the unauth /
        # bootstrap render. Once we've verified initData and have a user_id,
        # the AUTHORITATIVE locale is profile.lang from the DB — which
        # survives /language toggles even though Telegram caches the chat
        # menu button URL with whatever locale was current at /start time.
        url_locale = _locale_from_request(self.path, form)

        user = _verify_init_data(init_data)
        if user is None:
            if action == "day_data" or action.startswith("g_"):
                self._send_json(401, {"error": "unauthorized"})
            else:
                self._send_html(401, _unauthorized_html(locale=url_locale))
            return

        user_id = user["id"]
        first_name = user.get("first_name") or None

        from lib import stage_qa
        if stage_qa.active():
            self._send_json(403, {"error": "unavailable"})
            return
        _profile_for_locale = None
        # Read the authoritative locale from the user's profile in DB.
        # Falls back to the URL-derived locale only when no profile row exists
        # yet (i.e. user has not started onboarding).
        try:
            _conn_for_locale = get_conn()
            try:
                init_db(_conn_for_locale)
                _profile_for_locale = get_profile(_conn_for_locale, user_id)
            finally:
                try:
                    _conn_for_locale.close()
                except Exception:
                    pass
            from lib.i18n import locale_of as _locale_of
            locale = (_locale_of(_profile_for_locale) if _profile_for_locale
                      else _locale_from_init_user(user, url_locale))
        except Exception:
            print("dashboard locale error:", traceback.format_exc(), flush=True)
            locale = _locale_from_init_user(user, url_locale)

        from lib import age_policy
        if age_policy.pilot(user_id) and (age_policy.needs_age(_profile_for_locale, user_id)
                                         or age_policy.restricted(_profile_for_locale, user_id)):
            self._send_json(403, {"error": "unavailable"})
            return

        # Stream J: growth actions (Premium, invoice, share, emoji status).
        if action.startswith("g_"):
            code, payload = _growth_action(action, user, form, locale, init_data,
                                           host=self.headers.get("Host") or "")
            self._send_json(code, payload)
            return

        # F-12.5 (dashboard share): generate the weekly recap PNG and send it
        # to the user's chat via the bot. Mini App stays on screen so the JS
        # can show a "card sent" toast → tg.close() shortly after.
        if action == "request_recap":
            from lib.recap import build_user_recap
            # NOTE: get_profile is imported at module level (line 40).
            # Do NOT re-import it locally here — a local-scope `from
            # lib.database import get_profile` inside this function
            # makes Python treat `get_profile` as a LOCAL variable
            # throughout do_POST, so the locale block above hits
            # `UnboundLocalError: cannot access local variable
            # 'get_profile' where it is not associated with a value`
            # before this branch ever runs. That silently broke the
            # locale-from-profile lookup on chat-list opens (the
            # outer except caught the UnboundLocalError and fell back
            # to url_locale = 'en'). Diagnosed via Vercel runtime
            # logs 2026-05-27 after a month of confusion.
            from lib.telegram_helpers import send_photo
            conn = get_conn()
            try:
                init_db(conn)
                # FIX_PLAN 2.5: PNG render + Telegram upload per tap — limited
                # like other paid actions (lib/quotas.py, action share_recap).
                q = quotas.consume(conn, user_id, "share_recap")
                if not q.allowed:
                    self._send_json(429, {"ok": False, "error": "daily_limit",
                                          "message": quotas.rejection_text(q, "share_recap", locale)})
                    return
                profile = get_profile(conn, user_id)
                png, caption = build_user_recap(conn, user_id, profile, first_name)
                resp = send_photo(user_id, png, caption=caption)
            except Exception:
                print("dashboard recap error:", traceback.format_exc(), flush=True)
                self._send_json(500, {"ok": False, "error": "internal"})
                return
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            self._send_json(200, {"ok": bool(resp.get("ok"))})
            return

        # 2026-05: JSON endpoint that returns the same data blob the
        # full HTML render inlines via __DATA_JSON__. Phase 2 of the
        # dashboard refactor will switch the page to a fast shell HTML
        # that fires this XHR on load — eliminating the 5–7s spinner
        # wait between Telegram tapping "Dashboard" and seeing anything.
        if action == "initial_data":
            try:
                data = _load_initial_data(user, locale=locale, start=_start_param(init_data))
            except Exception:
                print("initial_data error:", traceback.format_exc(), flush=True)
                self._send_json(500, {"error": "internal"})
                return
            self._send_json(200, data)
            return

        # JSON endpoint for historical day fetches
        if action == "day_data":
            conn = get_conn()
            try:
                init_db(conn)
                max_days, lock_days = _history_policy(conn, user_id)
                if not _is_valid_date_in_range(date_param, max_days):
                    code, blob = 400, {"error": "invalid_date"}
                elif _day_is_locked(date_param, lock_days):
                    # Stream J: older days are kept, only shown with Premium.
                    code, blob = 403, {"error": "premium_required", "lock_days": lock_days}
                else:
                    code, blob = 200, _load_day_blob(conn, user_id, date_param)
            except Exception:
                print("day_data error:", traceback.format_exc(), flush=True)
                code, blob = 500, {"error": "internal"}
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            self._send_json(code, blob)
            return

        # No mutating actions from the dashboard right now (water logging
        # is bot-only). Empty tuple keeps the dispatch path future-proof.
        if action in ():
            conn = get_conn()
            try:
                _dispatch_action(conn, user_id, action)
            except Exception:
                print("dashboard action error:", traceback.format_exc(), flush=True)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        nonce = _new_nonce()
        try:
            body = _render_dashboard(user, nonce=nonce, locale=locale,
                                     start=_start_param(init_data) or _form_tab(form))
        except Exception:
            print("dashboard render error:", traceback.format_exc(), flush=True)
            body = "<pre>Dashboard error (see logs)</pre>"
        self._send_html(200, body, nonce=nonce)


# ---------------------------------------------------------------- Bootstrap --

_BOOTSTRAP_HTML = """<!DOCTYPE html>
<html lang="__LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KusWise Bot</title>
<link rel="icon" type="image/png" href="/logo.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<script src="__TG_SDK__"></script>
<style>
  /* KusWise 2.0 palette, same as the dashboard below. */
  :root { color-scheme: dark; --bg: #111214; --text: #F3EDDF; --hint: #B8B1A4;
          --section: #1C1D20; --gold: #D8B77B; --on-gold: #221C12;
          --ginger: #F9961E; --track: #2D2922; --bad: #F4A7A0; }
  [data-theme="light"] { color-scheme: light; --bg: #F6F0E5; --text: #332B21;
          --hint: #776348; --section: #FFFAF0; --gold: #805B22; --on-gold: #FFF6E5;
          --ginger: #EC8A1C; --track: #EBDFCA; --bad: #A6302A; }
  body { margin: 0; padding: 40px 20px;
         font-family: -apple-system, system-ui, sans-serif;
         background: var(--bg); color: var(--text); text-align: center; }
  .spinner { width: 32px; height: 32px; margin: 20px auto;
             border: 3px solid var(--track);
             border-top-color: var(--ginger);
             border-radius: 50%; animation: spin 0.8s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .diag { margin-top: 20px; padding: 12px;
          background: var(--section);
          border-radius: 8px;
          font-family: ui-monospace, Menlo, monospace; font-size: 0.75em;
          color: var(--hint); text-align: left;
          word-break: break-all; }
  .err { color: var(--bad); }
  button { background: var(--gold);
           color: var(--on-gold); border: 0;
           padding: 11px 20px; border-radius: 999px; font-size: 1em; font-weight: 600;
           margin-top: 14px; cursor: pointer; font-family: inherit; }
</style>
</head>
<body>
<div id="loading">
  <div class="spinner"></div>
  <p id="loadingText">__LABEL_LOADING__</p>
</div>
<div id="error" style="display:none"></div>
<script nonce="__NONCE__">
(function(){
  var LALL = __JS_LABELS__;
  var LANG = '__LANG__';
  var TAB = '__TAB__';
  // Stream J: a launch without ?lang= (Main Mini App, one URL for all)
  // takes the language from Telegram's own language_code.
  if (__AUTO_LANG__) {
    try {
      var u = window.Telegram.WebApp.initDataUnsafe.user || {};
      var lc = String(u.language_code || '').toLowerCase().split('-')[0];
      LANG = (lc === 'uk' || lc === 'ua' || lc === 'ru' || lc === 'be') ? 'uk' : 'en';
    } catch (e) {}
  }
  var L = LALL[LANG] || LALL.en;
  document.documentElement.lang = LANG;
  document.getElementById('loadingText').textContent = L.loading;
  function applyTheme() {
    var tg = window.Telegram && window.Telegram.WebApp;
    var tp = (tg && tg.themeParams) || {};
    for (var k in tp) {
      if (tp.hasOwnProperty(k)) {
        document.documentElement.style.setProperty('--tg-theme-' + k.replace(/_/g,'-'), tp[k]);
      }
    }
    var scheme = (tg && tg.colorScheme) || 'dark';
    document.documentElement.dataset.theme = scheme;
    var bg = scheme === 'light' ? '#F6F0E5' : '#111214';
    try { tg.setHeaderColor(bg); tg.setBackgroundColor(bg); } catch (e) {}
  }
  applyTheme();

  function findInitData() {
    var tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData) return {source:'sdk', value:tg.initData};
    if (window.location.hash && window.location.hash.indexOf('tgWebAppData') !== -1) {
      var hash = window.location.hash.charAt(0) === '#'
        ? window.location.hash.substring(1) : window.location.hash;
      try {
        var params = new URLSearchParams(hash);
        var raw = params.get('tgWebAppData');
        if (raw) return {source:'hash', value:raw};
      } catch(e) {}
    }
    return null;
  }

  // FIX_PLAN 2.17: error box built with textContent only.
  function el(tag, text, cls) {
    var n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  }
  function showError() {
    document.getElementById('loading').style.display = 'none';
    var err = document.getElementById('error');
    var tg = window.Telegram && window.Telegram.WebApp;
    var hasSDK = !!tg, hasInitData = !!(tg && tg.initData);
    while (err.firstChild) err.removeChild(err.firstChild);
    err.appendChild(el('h2', L.err_title, 'err'));
    err.appendChild(el('p', L.err_p1));
    err.appendChild(el('p', L.err_p2));
    var btn = el('button', L.retry);
    btn.addEventListener('click', function(){ location.reload(); });
    err.appendChild(btn);
    var diag = el('div', null, 'diag');
    [
      'has Telegram SDK: ' + hasSDK,
      'has initData: ' + hasInitData,
      'SDK version: ' + ((tg && tg.version) || '(no SDK)'),
      'platform: ' + ((tg && tg.platform) || '(unknown)'),
      'user-agent: ' + navigator.userAgent.substring(0, 200)
    ].forEach(function(line){ diag.appendChild(el('div', line)); });
    err.appendChild(diag);
    err.style.display = 'block';
  }

  function proceed(initDataStr) {
    var tg = window.Telegram && window.Telegram.WebApp;
    if (tg) {
      try { tg.ready(); } catch(e) {}
      try { tg.expand && tg.expand(); } catch(e) {}
    }
    // Submit a real form POST instead of fetch + document.write. With the
    // strict CSP nonce in place, document.write keeps the original page's
    // CSP active, which has the bootstrap's nonce — not the rendered
    // dashboard's nonce — so the rendered page's inline scripts get blocked.
    // A full form navigation lets the browser apply the new response's CSP
    // (and matching nonce) to the new document.
    var form = document.createElement('form');
    form.method = 'POST';
    form.action = window.location.pathname;
    form.style.display = 'none';
    var inp = document.createElement('input');
    inp.type = 'hidden';
    inp.name = 'initData';
    inp.value = initDataStr;
    form.appendChild(inp);
    // F-2b Chunk 7: forward locale to the POST handler so the dashboard
    // SSR uses the same language as the bootstrap.
    var langInp = document.createElement('input');
    langInp.type = 'hidden';
    langInp.name = 'lang';
    langInp.value = LANG;
    form.appendChild(langInp);
    if (TAB) {
      var tabInp = document.createElement('input');
      tabInp.type = 'hidden';
      tabInp.name = 'tab';
      tabInp.value = TAB;
      form.appendChild(tabInp);
    }
    document.body.appendChild(form);
    form.submit();
  }

  var attempts = 0;
  function tick() {
    var data = findInitData();
    if (data) { proceed(data.value); return; }
    attempts++;
    if (attempts > 20) { showError(); return; }
    setTimeout(tick, 100);
  }
  tick();
})();
</script>
</body>
</html>"""


def _bootstrap_labels(locale: str) -> dict:
    keys = ("dash.bootstrap_err_title", "dash.bootstrap_err_p1",
            "dash.bootstrap_err_p2", "dash.bootstrap_retry", "dash.bootstrap_loading")
    # JS reads L.err_title, L.err_p1, L.err_p2, L.retry, L.loading.
    return {k.split(".", 1)[1].replace("bootstrap_", ""): _i18n_t(k, locale=locale) for k in keys}


def _render_bootstrap(nonce: str, locale: str = "en", auto_lang: bool = False,
                      tab: str = "") -> str:
    """Build the bootstrap page HTML for a given locale + CSP nonce.

    Both languages' labels are embedded: with ``auto_lang`` (no ``?lang=``
    in the URL, e.g. the Main Mini App) the page picks one from
    ``initDataUnsafe.user.language_code``; the server re-checks the
    language from the signed initData on the POST that follows."""
    js_labels = _json_for_script({"uk": _bootstrap_labels("uk"), "en": _bootstrap_labels("en")})
    tab = "".join(c for c in (tab or "") if c.isalnum())[:16]
    return (
        _BOOTSTRAP_HTML
        .replace("__TG_SDK__", TELEGRAM_SDK_URL)
        .replace("__NONCE__", _esc(nonce))
        .replace("__LANG__", locale if locale in ("uk", "en") else "en")
        .replace("__AUTO_LANG__", "true" if auto_lang else "false")
        .replace("__TAB__", tab)
        .replace("__LABEL_LOADING__", _esc(_i18n_t("dash.bootstrap_loading", locale=locale)))
        .replace("__JS_LABELS__", js_labels)
    )


def _locale_from_init_user(user: dict, fallback: str = "en") -> str:
    """Language for a user without a profile yet: Telegram's
    ``language_code`` from the signed initData, not the URL (stream J)."""
    from lib.i18n import normalize_lang
    code = (user or {}).get("language_code")
    return normalize_lang(code) if code else fallback


def _form_tab(form: dict) -> str:
    raw = ((form or {}).get("tab") or [""])[0]
    return "".join(c for c in raw if c.isalnum())[:16]


def _unauthorized_html(locale: str = "en") -> str:
    h1 = _esc(_i18n_t("dash.unauth_h1", locale=locale))
    # _i18n_t returns the body raw (no <b> escaping needed; static text).
    p = _i18n_t("dash.unauth_p", locale=locale)
    return f"""<!DOCTYPE html>
<html lang="{locale}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KusWise Bot</title>
<link rel="icon" type="image/png" href="/logo.png">
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; padding: 40px 20px;
         font-family: -apple-system, system-ui, sans-serif;
         background: #111214; color: #F3EDDF; text-align: center; }}
  h1 {{ color: #F7A13A; }}
</style></head>
<body>
<h1>{h1}</h1>
<p>{_esc(p)}</p>
</body></html>"""


# ------------------------------------------------------------ Dashboard SSR --

_MEAL_TYPE_ORDER = ["breakfast", "lunch", "dinner", "snack"]


def _goal_label(goal: str | None, locale: str = "en") -> str:
    if not goal:
        return ""
    return _i18n_t(f"dash.goal_{goal}", locale=locale)


def _sex_label(sex: str | None, locale: str = "en") -> str:
    if not sex:
        return ""
    return _i18n_t(f"dash.sex_{sex}", locale=locale)


def _load_initial_data(user: dict, locale: str = "en", start: str = "") -> dict:
    """Build the full dashboard data blob that the page renders from.

    Returns the JSON-serializable dict that was previously inlined into
    the HTML via ``__DATA_JSON__``. Used by:
      * ``_render_dashboard`` (the legacy SSR-everything path) — until
        Phase 2 of the 2026-05 refactor splits the render into a fast
        shell + an XHR for this dict.
      * The ``action=initial_data`` POST endpoint — Phase 2's JSON
        endpoint that the JS shell will call on load.

    All DB queries for the initial render live here, in one place, so
    the two consumers stay in lockstep.
    """
    user_id = user["id"]
    first_name = user.get("first_name") or ("friend" if locale == "en" else "друже")  # noqa: i18n
    username = user.get("username") or ""
    today = _today_str()

    conn = get_conn()
    growth = None
    try:
        init_db(conn)
        profile = get_profile(conn, user_id) or {}
        try:
            # Meals are dated by the user's own time zone (stream B), so
            # "today" on the dashboard is the user's today, not Kyiv's.
            from lib.datehelpers import today_str_user
            today = today_str_user(profile)
        except Exception:
            pass
        # Stream J: an invite opened as the Mini App (startapp=ref_<code>).
        if start.startswith("ref_"):
            from lib import referrals
            referrals.attach(conn, user_id, start, profile, via="miniapp")
        max_days, lock_days = _history_policy(conn, user_id)
        today_blob = _load_day_blob(conn, user_id, today)
        history_30_rows = get_history(conn, user_id, days=PRELOAD_DAYS)
        if lock_days:
            # The free plan shows the last FREE_HISTORY_DAYS; aggregates of
            # older days are not sent either.
            history_30_rows = [r for r in history_30_rows
                               if not _day_is_locked(str(r.get("date") or ""), lock_days, today)]
        water_target = int(get_water_target(conn, user_id) or 2000)
        # 2026-05 quick win B: pass profile in so get_adherence_stats
        # doesn't re-fetch it. Also caps the SELECT to 90 days (quick
        # win C) so the slowest query on this page stays bounded.
        adherence = get_adherence_stats(conn, user_id, profile=profile)
        weight_history_rows = get_weight_history(conn, user_id, limit=90)
        streak_row = get_streak(conn, user_id)
        latest_rec = get_latest_recommendation(conn, user_id)
        try:
            from lib import referrals
            referrals.check(conn, user_id)  # settle this user's own invite
        except Exception:
            print("referral check error:", traceback.format_exc(), flush=True)
        training_days = sorted(targets_mod.get_days(conn, user_id))
        training_marks = targets_mod.get_marks(conn, user_id)
        if flags.is_enabled("growth", user_id):
            try:
                growth = _growth_blob(conn, user, profile, locale, start,
                                      streak_row, lock_days)
            except Exception:
                print("growth blob error:", traceback.format_exc(), flush=True)
                try:
                    conn.rollback()
                except Exception:
                    pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

    cal_target = int(targets_mod.norm(profile) or 2000)
    weight_kg = profile.get("weight_kg")
    goal = profile.get("goal")
    if targets_mod.manual_macros(profile):
        macros = targets_mod.manual_macros(profile)
    elif weight_kg and goal:
        macros = macro_gram_targets_from_profile(float(weight_kg), goal, profile.get("target_weight_kg"),
                                                 profile.get("age"))
    else:
        macros = macro_gram_targets(cal_target)

    # Aggregates blob: map date -> {calories, protein, carbs, fat, has_meals}
    history_map = {}
    for r in history_30_rows:
        d = str(r.get("date") or "")
        if not d:
            continue
        history_map[d] = {
            "calories": round(r.get("calories") or 0),
            "protein":  round(r.get("protein") or 0),
            "carbs":    round(r.get("carbs") or 0),
            "fat":      round(r.get("fat") or 0),
            # No meal_count in get_history(); infer "has meals" from any non-zero column
            "has_meals": bool(
                (r.get("calories") or 0) or (r.get("protein") or 0)
                or (r.get("carbs") or 0) or (r.get("fat") or 0)
            ),
        }

    target_weight_kg = profile.get("target_weight_kg")
    # F-5: pull goals projection + actual progress so the dashboard can render
    # weeks-to-goal, projected date, and on-track classification. REV #10: the
    # try/except still wraps the math (NaN, division-by-zero) — just no longer
    # also masking a closed-conn fetch error.
    try:
        from lib import goals as _goals
        _proj = _goals.projection_for_profile(profile)
        _hist = weight_history_rows[:20]  # what goals.py needs
        _actual = _goals.actual_weekly_delta(_hist, window_weeks=4)
        _status = (
            _goals.classify_actual_vs_target(_actual, _proj.weekly_delta_kg)
            if _actual is not None else None
        )
        goals_blob = {
            "weekly_delta_kg":     _proj.weekly_delta_kg,
            "weeks_to_goal":       _proj.weeks_to_goal,
            "projected_date":      _proj.projected_date.isoformat() if _proj.projected_date else None,
            "reason":              _proj.reason,
            "actual_weekly_delta": _actual,
            "status":              _status,
        }
    except Exception:
        goals_blob = {
            "weekly_delta_kg":     0.0,
            "weeks_to_goal":       None,
            "projected_date":      None,
            "reason":              "no_current",
            "actual_weekly_delta": None,
            "status":              None,
        }

    # Top-level weight_history for the chart on the Profile tab. Reuses the
    # same fetch as goals_blob — one DB hit, two consumers.
    weight_history = []
    for r in weight_history_rows:
        try:
            recorded = r.get("recorded_at")
            if hasattr(recorded, "isoformat"):
                recorded = recorded.isoformat()
            weight_history.append({
                "recorded_at": recorded,
                "weight_kg": float(r.get("weight_kg") or 0),
            })
        except Exception:
            continue
    streak_line = _build_streak_line(streak_row, locale)
    profile_blob = {
        "age":              profile.get("age"),
        "sex":              profile.get("sex") or "",
        "weight_kg":        float(weight_kg) if weight_kg else None,
        "height_cm":        profile.get("height_cm"),
        "gym_per_week":     profile.get("gym_per_week"),
        "goal":             goal or "",
        "target_weight_kg": float(target_weight_kg) if target_weight_kg else None,
        "weekly_delta_kg":  profile.get("weekly_delta_kg"),  # raw user setting (None if unset)
        "goals":            goals_blob,
    }
    fiber_target, sugar_target = _fiber_sugar_targets(profile, cal_target)
    targets_blob = {
        "calories":  cal_target,
        "protein":   int(macros.get("protein") or 0),
        "carbs":     int(macros.get("carbs") or 0),
        "fat":       int(macros.get("fat") or 0),
        "fiber_g":   fiber_target,
        "sugar_g":   sugar_target,
        "water_ml":  water_target,
    }

    # Training days: the page raises the norm on those dates (targetsFor).
    training_blob = {"days": training_days, "marks": training_marks,
                     "kcal": 0, "carbs": 0, "protein": 0}
    if profile.get("daily_calorie_target") and not targets_mod.manual_macros(profile):
        training_blob.update(targets_mod.bonus(profile))

    return {
        "user":              {"first_name": first_name, "username": username},
        "today":             today,
        "selected_date":     today,
        "history_max_days":  max_days,
        "history_lock_days": lock_days,
        "growth":            growth,
        "preload_days":      PRELOAD_DAYS,
        "profile":           profile_blob,
        "targets":           targets_blob,
        "training":          training_blob,
        "today_blob":        today_blob,
        "history":           history_map,
        "adherence":         adherence,
        "weight_history":    weight_history,
        "streak_line":       streak_line,
        "latest_recommendation": latest_rec,
        "goal_ua":           _goal_label(goal, locale=locale),
        "sex_ua":            _sex_label(profile.get("sex"), locale=locale),
        "bot_url":           f"https://t.me/{TELEGRAM_BOT_USERNAME}" if TELEGRAM_BOT_USERNAME else "",
    }


# ------------------------------------------------------------ Stream J --
# Growth layer of the dashboard, behind the ``growth`` flag: Premium status
# and payment from the Mini App (4.12, 5.5), the 14-day free window, share to
# a chat / Stories (N27), invite a friend (N14), streak emoji status (N29),
# add to home screen (N30). All Telegram.WebApp calls stay on this page —
# the Mini App's own origin (PLATFORM_CHECKS §10).

HOME_SCREEN_MIN_STREAK = 3          # N30: offer after the 3rd day of a streak
_START_TABS = {                     # startapp / ?tab= → tab + card to scroll to
    "history": ("overview", ""), "today": ("overview", ""),
    "meals": ("meals", ""), "profile": ("profile", ""),
    "streak": ("profile", "streakCard"), "goals": ("profile", "profileGrid"),
    "premium": ("profile", "gPremiumCard"), "invite": ("profile", "gInviteCard"),
}


def _growth_labels(locale: str) -> dict:
    from lib.i18n import _load
    out = {}
    for key in _load("en"):
        if key.startswith("growth_j.dash_"):
            out[key[len("growth_j.dash_"):]] = _i18n_t(key, locale=locale)
    return out


def _days_word(n: int, locale: str) -> str:
    return pluralize(n, locale, _i18n_t("growth_j.day_one", locale=locale),
                     _i18n_t("growth_j.day_few", locale=locale),
                     _i18n_t("growth_j.day_many", locale=locale))


def _premium_blob(conn, user_id: int, profile: dict, locale: str) -> dict | None:
    """Premium status for the profile tab (4.12). None while ``billing`` is
    off for the user. Texts and rules are stream D's (/premium screen)."""
    if not flags.is_enabled("billing", user_id):
        return None
    from lib import billing
    from lib.handlers import payments as pay
    from lib.telegram_helpers import html_to_plain

    prof = dict(profile or {})
    prof.setdefault("lang", locale)
    st = billing.premium_status(conn, user_id)
    sub = st.get("subscription")
    renewing, resumable = pay._renewing(st), pay._resumable(st)
    L = _growth_labels(locale)
    if st["active"] and renewing:
        text = L["premium_renews"].format(date=pay._date(sub["expires_at"], prof))
    elif st["active"] and resumable:
        text = L["premium_canceled"].format(date=pay._date(st["until"], prof))
    elif st["active"] and st["source"] == billing.GRANT_TRIAL:
        text = L["premium_trial"].format(date=pay._date(st["until"], prof))
    elif st["active"]:
        text = L["premium_until"].format(date=pay._date(st["until"], prof))
    else:
        text = L["premium_free"].format(days=FREE_HISTORY_DAYS)
    plans = []
    if not renewing:
        if not resumable:
            plans.append({"plan": billing.PLAN_MONTH,
                          "label": L["btn_month"].format(stars=billing.PRICE_MONTH_STARS)})
        if billing.plan_offered(billing.PLAN_YEAR):
            plans.append({"plan": billing.PLAN_YEAR,
                          "label": L["btn_year"].format(stars=billing.PRICE_YEAR_STARS)})
        if billing.half_price_eligible(conn, user_id):
            plans.append({"plan": billing.PLAN_HALF,
                          "label": L["btn_half"].format(stars=billing.PRICE_HALF_STARS)})
    return {
        "active": bool(st["active"]),
        "text": text,
        "manage": L["premium_manage"] if (renewing or resumable) else "",
        "plans": plans,
        "terms_accepted": billing.terms_accepted(conn, user_id),
        "terms_text": html_to_plain(pay._terms_prompt(prof)),
    }


def _growth_blob(conn, user: dict, profile: dict, locale: str, start: str,
                 streak_row: dict | None, lock_days: int) -> dict:
    from lib import referrals, share
    from lib.datehelpers import today_str_user

    user_id = user["id"]
    streak = share.effective_streak(streak_row, today_str_user(profile or {}))
    referrals.check_for_user(conn, user_id)
    ref = referrals.summary(conn, user_id)
    ref["share_url"] = referrals.share_url(
        ref["link"], _i18n_t("growth_j.ref_share_text", locale=locale, days=ref["bonus_days"]))
    row = referrals.store_for(conn).get(user_id) or {}
    emoji_on = bool(row.get("emoji_granted_at"))
    if emoji_on:
        share.refresh_emoji_status(conn, user_id, streak)  # only calls Telegram on change
    tab, anchor = _START_TABS.get((start or "").lower(), ("", ""))
    L = _growth_labels(locale)
    return {
        "labels": L,
        "tg_premium": bool(user.get("is_premium")),
        "premium": _premium_blob(conn, user_id, profile, locale),
        "lock_days": lock_days,
        "streak": streak,
        "streak_days": _days_word(streak, locale),
        "home_min_streak": HOME_SCREEN_MIN_STREAK,
        "emoji": {
            # Statuses are a Telegram Premium feature (PLATFORM_CHECKS §8).
            "show": bool(user.get("is_premium")) and share.emoji_available(),
            "on": emoji_on,
        },
        "referral": {
            "link": ref["link"], "share_url": ref["share_url"],
            "invited": ref["invited"], "rewarded": ref["rewarded"],
            "body": L["invite_body"].format(min_days=ref["min_days"], days=ref["bonus_days"]),
            "stats": L["invite_stats"].format(invited=ref["invited"], rewarded=ref["rewarded"])
            if ref["invited"] else "",
        },
        "start_tab": tab,
        "start_anchor": anchor,
    }


def _share_host(request_host: str) -> str:
    from lib.telegram_helpers import _HOST_RE, _resolve_host
    host = _resolve_host()
    if host:
        return host
    host = (request_host or "").strip().lower()
    return host if host and _HOST_RE.match(host) else ""


def _growth_action(action: str, user: dict, form: dict, locale: str,
                   init_data: str, host: str = "") -> tuple[int, dict]:
    """POST ``g_*`` actions of the dashboard. Returns (HTTP code, JSON)."""
    user_id = user["id"]
    if not flags.is_enabled("growth", user_id):
        return 403, {"ok": False, "error": "unavailable"}
    arg = lambda k: ((form.get(k) or [""])[0])  # noqa: E731
    conn = get_conn()
    try:
        init_db(conn)
        profile = get_profile(conn, user_id) or {}
        if action == "g_premium":
            return 200, {"ok": True, "premium": _premium_blob(conn, user_id, profile, locale)}
        if action in ("g_terms", "g_invoice"):
            return _invoice_action(conn, action, user_id, profile, locale, arg("plan"))
        if action == "g_share":
            return _share_action(conn, user_id, profile, locale, arg("kind"), host)
        if action in ("g_emoji_on", "g_emoji_off"):
            from lib import share
            from lib.database import get_streak
            from lib.datehelpers import today_str_user
            if action == "g_emoji_off":
                return 200, share.disable_emoji_status(conn, user_id)
            if not user.get("is_premium") or not share.emoji_available():
                return 403, {"ok": False, "error": "not_available"}
            streak = share.effective_streak(get_streak(conn, user_id), today_str_user(profile))
            return 200, share.enable_emoji_status(conn, user_id, streak)
        return 400, {"ok": False, "error": "unknown_action"}
    except Exception:
        print("growth action error:", action, traceback.format_exc(), flush=True)
        return 500, {"ok": False, "error": "internal"}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _invoice_action(conn, action: str, user_id: int, profile: dict, locale: str,
                    plan: str) -> tuple[int, dict]:
    """4.12: an invoice link for ``Telegram.WebApp.openInvoice``. Same rules
    as stream D's /premium buttons: terms first, no second subscription,
    half price once."""
    from lib import billing
    from lib.handlers import payments as pay

    if not flags.is_enabled("billing", user_id):
        return 403, {"ok": False, "error": "billing_off"}
    if action == "g_terms":
        billing.accept_terms(conn, user_id)
        return 200, {"ok": True}
    if not billing.plan_offered(plan):
        return 400, {"ok": False, "error": "bad_plan"}
    if not billing.terms_accepted(conn, user_id):
        return 200, {"ok": False, "error": "terms"}
    st = billing.premium_status(conn, user_id)
    if plan == billing.PLAN_MONTH and pay._renewing(st):
        return 200, {"ok": False, "error": "already"}
    if plan == billing.PLAN_HALF and not billing.half_price_eligible(conn, user_id):
        return 200, {"ok": False, "error": "half_used"}
    prof = dict(profile or {})
    prof.setdefault("lang", locale)
    name = pay._PLAN_KEYS[plan]
    stars = billing.PLANS[plan]["stars"]
    link = billing.create_invoice_link(
        plan, user_id,
        title=pay._t(f"billing_d.invoice_title_{name}", prof),
        description=pay._t(f"billing_d.invoice_desc_{name}", prof, stars=stars),
        label=pay._t(f"billing_d.invoice_label_{name}", prof),
    )
    if not link:
        return 502, {"ok": False, "error": "invoice_failed"}
    return 200, {"ok": True, "link": link}


def _share_action(conn, user_id: int, profile: dict, locale: str, kind: str,
                  host: str) -> tuple[int, dict]:
    """N27: a prepared inline message (chat) or a card URL (Stories)."""
    from lib import referrals, share
    from lib.datehelpers import today_str_user

    kind = share.CARD_STORY if kind == "story" else share.CARD_SQUARE
    q = quotas.consume(conn, user_id, "share_recap")
    if not q.allowed:
        return 429, {"ok": False, "error": "daily_limit",
                     "message": quotas.rejection_text(q, "share_recap", locale)}
    h = _share_host(host)
    if not h:
        return 500, {"ok": False, "error": "no_host"}
    url = share.image_url(h, share.sign_token(user_id, kind, locale))
    link = referrals.invite_link(referrals.code_for(conn, user_id))
    stats = share.week_stats(conn, user_id, today_str_user(profile or {}))
    if kind == share.CARD_STORY:
        lines = share.card_lines(stats, locale)
        text = _i18n_t("growth_j.dash_story_text", locale=locale,
                       streak=lines["big"], days=lines["big_label"])
        return 200, {"ok": True, "url": url, "text": text[:200], "link": link,
                     "link_name": _i18n_t("growth_j.dash_story_link", locale=locale)[:48]}
    prepared = share.prepare_share_message(
        user_id, url, share.share_caption(stats, locale, link),
        _i18n_t("growth_j.dash_story_link", locale=locale), link)
    if not prepared:
        return 502, {"ok": False, "error": "prepare_failed"}
    return 200, {"ok": True, "id": prepared["id"]}


def _render_dashboard(user: dict, nonce: str = "", locale: str = "en", start: str = "") -> str:
    """Render the full dashboard HTML with all data inlined.

    2026-05 Phase 1: delegates data fetch to `_load_initial_data` so the
    same dict can also be served as JSON via the `action=initial_data`
    endpoint. Phase 2 will replace this function with a shell that lets
    the client fetch via XHR.
    """
    data = _load_initial_data(user, locale=locale, start=start)
    g = bool(data.get("growth"))
    body = (
        _DASHBOARD_HTML
        .replace("__GROWTH_TOP__", _GROWTH_TOP_HTML if g else "")
        .replace("__GROWTH_SHARE__", _GROWTH_SHARE_HTML if g else "")
        .replace("__GROWTH_PROFILE__", _GROWTH_PROFILE_HTML if g else "")
        .replace("__GROWTH_SCRIPT__", _GROWTH_SCRIPT if g else "")
        .replace("__TG_SDK__", TELEGRAM_SDK_URL)
        .replace("__NONCE__", _esc(nonce))
        .replace("__LANG__", locale)
        .replace("__JS_LABELS__", _build_js_labels(locale))
    )
    # Static HTML labels — interpolated server-side.
    static_labels = {
        "WATER":              _i18n_t("dash.water",              locale=locale),
        "WATER_UNITS":        _i18n_t("dash.water_units",        locale=locale),
        "CAL_REMAINING":      _i18n_t("dash.cal_remaining",      locale=locale),
        "CAL_REMAINING_UNIT": _i18n_t("dash.cal_remaining_unit", locale=locale),
        "MACRO_H2":           _i18n_t("dash.macro_h2",           locale=locale),
        "MACRO_PROTEIN":      _i18n_t("dash.macro_protein",      locale=locale),
        "MACRO_CARBS":        _i18n_t("dash.macro_carbs",        locale=locale),
        "MACRO_FAT":          _i18n_t("dash.macro_fat",          locale=locale),
        "MACRO_FIBER":        _i18n_t("dash.macro_fiber",        locale=locale),
        "MACRO_SUGAR":        _i18n_t("dash.macro_sugar",        locale=locale),
        "COACH_TITLE":        _i18n_t("dash.coach_title",        locale=locale),
        "CAL_BARS_TITLE":     _i18n_t("dash.cal_bars_title",     locale=locale),
        "WEIGHT_CHART_TITLE": _i18n_t("dash.weight_chart_title", locale=locale),
        "SUMMARY":            _i18n_t("dash.summary",            locale=locale),
        "SHARE_H2":           _i18n_t("dash.share_h2",           locale=locale),
        "SHARE_BLURB":        _i18n_t("dash.share_blurb",        locale=locale),
        "SHARE_BTN":          _i18n_t("dash.share_btn",          locale=locale),
        "MEALS_H2":           _i18n_t("dash.meals_h2",           locale=locale),
        "MEALS_LOADING":      _i18n_t("dash.meals_loading",      locale=locale),
        "MEALS_HINT":         _i18n_t("dash.meals_hint",         locale=locale),
        "PROFILE_H2":         _i18n_t("dash.profile_h2",         locale=locale),
        "DAILY_TARGETS":      _i18n_t("dash.daily_targets",      locale=locale),
        "ALLTIME_AVG":        _i18n_t("dash.alltime_avg",        locale=locale),
        "ADHERENCE":          _i18n_t("dash.adherence",          locale=locale),
        "STREAK_H2":          _i18n_t("dash.streak_h2",          locale=locale),
        "STREAK_PILL_ZERO":   _i18n_t("dash.streak_pill_zero",   locale=locale),
        "NAV_OVERVIEW":       _i18n_t("dash.nav_overview",       locale=locale),
        "NAV_MEALS":          _i18n_t("dash.nav_meals",          locale=locale),
        "NAV_PROFILE":        _i18n_t("dash.nav_profile",        locale=locale),
    }
    for k, v in static_labels.items():
        body = body.replace(f"__LABEL_{k}__", v)
    # FIX_PLAN 2.17: user data goes in LAST, so a meal named "__NONCE__" or
    # "__LABEL_X__" can never be expanded by a later placeholder pass.
    body = body.replace("__DATA_JSON__", _json_for_script(data))
    return body


_GROWTH_TOP_HTML = r"""  <div class="card g-card" id="gLocked" hidden>
    <h2 id="gLockedTitle"></h2>
    <p id="gLockedBody"></p>
    <div class="g-btns"><button type="button" id="gLockedBtn"></button></div>
  </div>
"""

_GROWTH_SHARE_HTML = r"""      <div class="g-btns">
        <button type="button" id="gShareChat"></button>
        <button type="button" id="gShareStory" class="secondary"></button>
      </div>
      <p class="g-terms" id="gShareHint"></p>
"""

_GROWTH_PROFILE_HTML = r"""    <div class="card g-card" id="gPremiumCard" hidden>
      <h2 id="gPremiumH2"></h2>
      <p id="gPremiumText"></p>
      <p class="g-terms" id="gPremiumManage"></p>
      <div id="gTerms" hidden>
        <p class="g-terms" id="gTermsText"></p>
        <div class="g-btns"><button type="button" id="gTermsBtn"></button></div>
      </div>
      <div class="g-btns" id="gPlans"></div>
      <div class="g-status" id="gPremiumStatus"></div>
    </div>
    <div class="card g-card" id="gHomeCard" hidden>
      <h2 id="gHomeH2"></h2>
      <p id="gHomeBody"></p>
      <div class="g-btns"><button type="button" id="gHomeBtn"></button></div>
      <div class="g-status" id="gHomeStatus"></div>
    </div>
    <div class="card g-card" id="gInviteCard">
      <h2 id="gInviteH2"></h2>
      <p id="gInviteBody"></p>
      <p class="g-link" id="gInviteLink"></p>
      <p class="g-terms" id="gInviteStats"></p>
      <div class="g-btns">
        <button type="button" id="gInviteBtn"></button>
        <button type="button" id="gInviteCopy" class="secondary"></button>
      </div>
      <div class="g-status" id="gInviteStatus"></div>
    </div>
    <div class="card g-card" id="gEmojiCard" hidden>
      <h2 id="gEmojiH2"></h2>
      <p id="gEmojiBody"></p>
      <div class="g-btns"><button type="button" id="gEmojiBtn"></button></div>
      <div class="g-status" id="gEmojiStatus"></div>
    </div>
    <p class="hint-line" id="gProgressHint"></p>
"""

# Everything is written with textContent; labels and data come from
# DATA.growth (server-side i18n), never from the URL.
_GROWTH_SCRIPT = r"""<script nonce="__NONCE__">
(function(){
  var G = DATA.growth;
  if (!G) return;
  var GL = G.labels || {};
  function $(id) { return document.getElementById(id); }
  function txt(id, s) { var e = $(id); if (e) e.textContent = s || ''; }
  function stat(id, s, cls) {
    var e = $(id); if (!e) return;
    e.textContent = s || '';
    e.className = 'g-status' + (cls ? ' ' + cls : '');
  }
  function can(ver, fn) {
    return !!TG && typeof TG[fn] === 'function' &&
      (typeof TG.isVersionAtLeast !== 'function' || TG.isVersionAtLeast(ver));
  }
  function post(params) {
    var body = 'initData=' + encodeURIComponent((TG && TG.initData) || '');
    for (var k in params) {
      if (params.hasOwnProperty(k)) body += '&' + encodeURIComponent(k) + '=' + encodeURIComponent(params[k]);
    }
    return fetch(window.location.pathname, {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: body,
      credentials: 'same-origin'
    }).then(function(r){ return r.json().catch(function(){ return {ok: false}; }); });
  }
  function goTo(tab, anchor) {
    setTab(tab);
    var el = anchor ? $(anchor) : null;
    if (el && el.scrollIntoView) setTimeout(function(){ el.scrollIntoView({behavior: 'smooth', block: 'start'}); }, 60);
  }

  // --- Locked days (free plan, 4.12 / owner decision: nothing is deleted)
  txt('gLockedTitle', GL.locked_title);
  txt('gLockedBody', fmt(GL.locked_body, {days: G.lock_days}));
  txt('gLockedBtn', GL.locked_btn);
  KW.showLocked = function(iso) {
    var empty = {date: iso, log: {calories: 0, protein: 0, carbs: 0, fat: 0, fiber: 0,
                 sugar: 0, meal_count: 0}, meals: [], water_ml: 0};
    try { renderOverview(empty); renderMeals(empty); } catch (e) {}
    $('gLocked').hidden = false;
  };
  KW.hideLocked = function() { $('gLocked').hidden = true; };
  $('gLockedBtn').addEventListener('click', function(){ goTo('profile', 'gPremiumCard'); });
  function unlockHistory() {
    HISTORY_LOCK_DAYS = 0;
    lockDate = null;
    minDate = addDays(todayDate, -3650);
    KW.hideLocked();
    renderSpinner();
  }

  // --- Premium status and payment in the Mini App (4.12, 5.5)
  var pendingPlan = null;
  function renderPremium(p) {
    var card = $('gPremiumCard');
    if (!p) { card.hidden = true; return; }
    G.premium = p;
    card.hidden = false;
    txt('gPremiumH2', GL.premium_h2);
    txt('gPremiumText', p.text);
    txt('gPremiumManage', p.manage);
    var box = $('gPlans');
    while (box.firstChild) box.removeChild(box.firstChild);
    (p.plans || []).forEach(function(pl){
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = pl.label;
      b.addEventListener('click', function(){ buy(pl.plan); });
      box.appendChild(b);
    });
    if (p.active && HISTORY_LOCK_DAYS) unlockHistory();
  }
  function refreshPremium(ms) {
    setTimeout(function(){
      post({action: 'g_premium'}).then(function(j){ if (j && j.ok) renderPremium(j.premium); });
    }, ms);
  }
  function buy(plan) {
    if (!can('6.1', 'openInvoice')) { stat('gPremiumStatus', GL.share_unsupported, 'err'); return; }
    if (!G.premium.terms_accepted) {
      pendingPlan = plan;
      txt('gTermsText', G.premium.terms_text);
      txt('gTermsBtn', GL.terms_btn);
      $('gTerms').hidden = false;
      return;
    }
    stat('gPremiumStatus', GL.pay_pending);
    post({action: 'g_invoice', plan: plan}).then(function(j){
      if (j && j.ok && j.link) {
        stat('gPremiumStatus', '');
        TG.openInvoice(j.link, function(st){
          if (st === 'paid') {
            stat('gPremiumStatus', GL.pay_ok, 'ok');
            refreshPremium(1500); refreshPremium(5000);
          } else if (st === 'cancelled') stat('gPremiumStatus', GL.pay_cancelled);
          else if (st === 'pending') stat('gPremiumStatus', GL.pay_pending);
          else stat('gPremiumStatus', GL.pay_failed, 'err');
        });
      } else if (j && j.error === 'terms') {
        G.premium.terms_accepted = false; buy(plan);
      } else if (j && j.error === 'already') {
        stat('gPremiumStatus', GL.pay_already);
      } else {
        stat('gPremiumStatus', GL.pay_failed, 'err');
      }
    }).catch(function(){ stat('gPremiumStatus', GL.pay_failed, 'err'); });
  }
  $('gTermsBtn').addEventListener('click', function(){
    post({action: 'g_terms'}).then(function(j){
      if (j && j.ok) {
        G.premium.terms_accepted = true;
        $('gTerms').hidden = true;
        if (pendingPlan) buy(pendingPlan);
      } else stat('gPremiumStatus', GL.pay_failed, 'err');
    });
  });
  renderPremium(G.premium);

  // --- Share to a chat / Stories (N27)
  var sEl = $('shareStatus');
  function sStat(s, cls) { if (!sEl) return; sEl.className = 'share-status' + (cls ? ' ' + cls : ''); sEl.textContent = s || ''; }
  txt('gShareChat', GL.share_chat_btn);
  txt('gShareStory', GL.share_story_btn);
  txt('gShareHint', GL.share_hint);
  $('gShareChat').addEventListener('click', function(){
    if (!can('8.0', 'shareMessage')) { sStat(GL.share_unsupported, 'err'); return; }
    sStat(GL.share_preparing);
    post({action: 'g_share', kind: 'card'}).then(function(j){
      if (!j || !j.ok) { sStat((j && j.message) || GL.share_failed, 'err'); return; }
      TG.shareMessage(j.id, function(sent){ sStat(sent ? GL.share_done : '', sent ? 'ok' : ''); });
    }).catch(function(){ sStat(GL.share_failed, 'err'); });
  });
  $('gShareStory').addEventListener('click', function(){
    if (!can('7.8', 'shareToStory')) { sStat(GL.share_unsupported, 'err'); return; }
    sStat(GL.share_preparing);
    post({action: 'g_share', kind: 'story'}).then(function(j){
      if (!j || !j.ok) { sStat((j && j.message) || GL.share_failed, 'err'); return; }
      var params = {text: j.text};
      // Links in stories are a Telegram Premium feature.
      if (G.tg_premium && j.link) params.widget_link = {url: j.link, name: j.link_name};
      try { TG.shareToStory(j.url, params); sStat(''); } catch (e) { sStat(GL.share_failed, 'err'); }
    }).catch(function(){ sStat(GL.share_failed, 'err'); });
  });

  // --- Invite a friend (N14)
  var R = G.referral || {};
  txt('gInviteH2', GL.invite_h2);
  txt('gInviteBody', R.body);
  txt('gInviteLink', R.link);
  txt('gInviteStats', R.stats);
  txt('gInviteBtn', GL.invite_btn);
  txt('gInviteCopy', GL.invite_copy);
  $('gInviteBtn').addEventListener('click', function(){
    if (can('6.0', 'openTelegramLink') && R.share_url) TG.openTelegramLink(R.share_url);
  });
  $('gInviteCopy').addEventListener('click', function(){
    try {
      navigator.clipboard.writeText(R.link).then(function(){ stat('gInviteStatus', GL.invite_copied, 'ok'); });
    } catch (e) {}
  });

  // --- Streak emoji status, Telegram Premium only (N29)
  function renderEmoji() {
    var E = G.emoji || {};
    $('gEmojiCard').hidden = !E.show;
    if (!E.show) return;
    txt('gEmojiH2', GL.emoji_h2);
    txt('gEmojiBody', GL.emoji_body);
    txt('gEmojiBtn', E.on ? GL.emoji_btn_off : GL.emoji_btn_on);
  }
  $('gEmojiBtn').addEventListener('click', function(){
    var E = G.emoji || {};
    if (E.on) {
      post({action: 'g_emoji_off'}).then(function(j){
        E.on = false; stat('gEmojiStatus', GL.emoji_off); renderEmoji();
      });
      return;
    }
    if (!can('8.0', 'requestEmojiStatusAccess')) { stat('gEmojiStatus', GL.share_unsupported, 'err'); return; }
    // Must run inside the tap handler: Telegram ignores it otherwise.
    TG.requestEmojiStatusAccess(function(allowed){
      if (!allowed) { stat('gEmojiStatus', GL.emoji_denied); return; }
      post({action: 'g_emoji_on'}).then(function(j){
        if (j && j.ok) { E.on = true; stat('gEmojiStatus', GL.emoji_on, 'ok'); }
        else stat('gEmojiStatus', GL.emoji_failed, 'err');
        renderEmoji();
      });
    });
  });
  renderEmoji();

  // --- Add to home screen after a 3-day streak (N30)
  if (G.streak >= G.home_min_streak && can('8.0', 'checkHomeScreenStatus') && can('8.0', 'addToHomeScreen')) {
    TG.checkHomeScreenStatus(function(st){
      if (st !== 'missed') return;
      txt('gHomeH2', GL.home_h2);
      txt('gHomeBody', fmt(GL.home_body, {streak: G.streak, days: G.streak_days}));
      txt('gHomeBtn', GL.home_btn);
      $('gHomeCard').hidden = false;
    });
    $('gHomeBtn').addEventListener('click', function(){ TG.addToHomeScreen(); });
    try {
      TG.onEvent('homeScreenAdded', function(){
        stat('gHomeStatus', GL.home_added, 'ok');
        $('gHomeBtn').disabled = true;
      });
    } catch (e) {}
  }

  // --- History, streak and goals moved here from the command menu (5.1)
  txt('gProgressHint', GL.progress_hint);
  if (G.start_tab) goTo(G.start_tab, G.start_anchor);
})();
</script>"""


_DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="__LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>KusWise Bot</title>
<link rel="icon" type="image/png" href="/logo.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate">
<script src="__TG_SDK__"></script>
<style>
  /* KusWise 2.0 "Poster" palette (same tokens as the iPhone app,
     kuswise_app/src/theme/tokens.ts): graphite + gold for actions, the cat
     Kus's ginger as the visible second accent. Light/dark follows Telegram's
     colorScheme; Telegram's own theme colours are no longer used. */
  @font-face { font-family: 'Golos Text'; font-weight: 400; font-display: swap;
    src: url('/fonts/GolosText_400Regular.woff2') format('woff2'); }
  @font-face { font-family: 'Golos Text'; font-weight: 600; font-display: swap;
    src: url('/fonts/GolosText_600SemiBold.woff2') format('woff2'); }
  @font-face { font-family: 'Golos Text'; font-weight: 800; font-display: swap;
    src: url('/fonts/GolosText_800ExtraBold.woff2') format('woff2'); }
  @font-face { font-family: 'Literata'; font-style: italic; font-weight: 500; font-display: swap;
    src: url('/fonts/Literata_500Medium_Italic.woff2') format('woff2'); }
  @font-face { font-family: 'Caveat'; font-weight: 600; font-display: swap;
    src: url('/fonts/Caveat_600SemiBold.woff2') format('woff2'); }
  :root {
    color-scheme: dark;
    --bg: #111214;
    --bg-secondary: #262620;
    --bg-section: #1C1D20;
    --text: #F3EDDF;
    --hint: #B8B1A4;
    --link: #D8B77B;
    --button: #D8B77B;
    --button-text: #221C12;
    --accent: #F7A13A;
    --destructive: #F4A7A0;
    --separator: #3C3932;
    --track: #2D2922;
    --ring-bg: #2D2922;
    --ok: #D8B77B;
    --warn: #F7A13A;
    --over: #F4A7A0;
    --ginger: #F7A13A;
    --ginger-fill: #F9961E;
    --ginger-deep: #DE6C0E;
    --ginger-soft: #3B2716;
    --ginger-tint: linear-gradient(135deg, #4A2E14 0%, #1C1D20 70%);
    --water: #C9B48A;
    --nav-height: 68px;
    --kus-logo: url('/kus-dark.png');
  }
  [data-theme="light"] {
    color-scheme: light;
    --bg: #F6F0E5;
    --bg-secondary: #ECDFC5;
    --bg-section: #FFFAF0;
    --text: #332B21;
    --hint: #776348;
    --link: #805B22;
    --button: #805B22;
    --button-text: #FFF6E5;
    --accent: #9C460A;
    --destructive: #A6302A;
    --separator: #D6C5A7;
    --track: #EBDFCA;
    --ring-bg: #EBDFCA;
    --ok: #805B22;
    --warn: #C9640C;
    --over: #A6302A;
    --ginger: #9C460A;
    --ginger-fill: #EC8A1C;
    --ginger-deep: #C85A00;
    --ginger-soft: #F8DDB9;
    --ginger-tint: linear-gradient(135deg, #F7D3A4 0%, #FFFAF0 70%);
    --water: #8A6A35;
    --kus-logo: url('/kus-light.png');
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font-family: 'Golos Text', -apple-system, system-ui, 'Segoe UI', sans-serif;
    font-size: 15px; line-height: 1.45;
  }
  body {
    min-height: 100vh;
    padding-top: env(safe-area-inset-top, 0);
    padding-bottom: calc(var(--nav-height) + env(safe-area-inset-bottom, 0));
  }

  /* ---------- Brand bar ---------- */
  .brand {
    display: flex; align-items: center; justify-content: space-between;
    padding: 2px 4px 8px;
  }
  .brand-word { font-weight: 800; font-size: 1.25em; letter-spacing: -0.02em; }
  .brand-word i { font-style: normal; color: var(--ginger-fill); }
  .brand-kus {
    width: 38px; height: 38px; border-radius: 50%;
    background: var(--kus-logo) center / cover no-repeat;
    box-shadow: 0 0 0 2px var(--ginger-fill);
  }
  [data-theme="light"] .brand-kus { box-shadow: none; }

  /* ---------- Day spinner ---------- */
  .spinner-wrap {
    position: sticky; top: 0; z-index: 5;
    background: var(--bg);
    padding: 10px 10px 12px;
    border-bottom: 1px solid var(--separator);
    touch-action: pan-y;
    user-select: none;
  }
  .spinner-row {
    display: grid; grid-template-columns: repeat(7, 1fr);
    gap: 4px;
  }
  .day-cell {
    display: flex; flex-direction: column; align-items: center; gap: 5px;
    padding: 4px 0; border-radius: 12px;
    background: transparent; color: var(--hint);
    border: none; cursor: pointer; font-family: inherit;
  }
  .day-cell:disabled { opacity: 0.3; cursor: default; }
  .day-cell .dow {
    font-size: 0.72em; font-weight: 500;
  }
  .day-cell.today .dow {
    color: var(--text); font-weight: 600;
  }
  .day-cell .num {
    width: 34px; height: 34px; display: grid; place-items: center;
    border-radius: 50%; font-weight: 600; font-size: 0.95em;
    background: var(--bg-secondary); color: var(--text);
  }
  .day-cell.today .dow { color: var(--ginger); }
  .day-cell.today .num {
    background: var(--ginger-soft); color: var(--text);
    outline: 2px solid var(--ginger-fill); outline-offset: -2px;
  }
  .day-cell.selected:not(.today) .num {
    background: var(--button); color: var(--button-text);
  }
  .day-cell:disabled .num { background: transparent; }

  /* ---------- Content shell ---------- */
  main { padding: 12px 14px 20px; }
  section[hidden] { display: none !important; }

  h1.title { margin: 2px 0 2px; font-size: 1.35em;
    font-family: 'Literata', Georgia, serif; font-style: italic; font-weight: 500; }
  .sub { color: var(--hint); font-size: 0.9em; margin: 0 0 14px; }

  .card {
    background: var(--bg-section);
    border: 1px solid var(--separator);
    border-radius: 17px; padding: 14px 16px;
    margin-bottom: 12px;
  }
  .card h2 {
    margin: 0 0 10px; font-size: 0.74em; font-weight: 600;
    color: var(--ginger); text-transform: uppercase; letter-spacing: 0.12em;
  }

  /* ---------- Overview hero ---------- */
  .hero {
    display: grid; grid-template-columns: 1fr auto 1fr;
    gap: 10px; align-items: center;
    background: var(--ginger-tint); border-radius: 24px;
    border: 1px solid var(--separator);
    padding: 18px 14px; margin-bottom: 12px;
  }
  .hero-side {
    text-align: center;
  }
  .hero-side .label {
    font-size: 0.78em; color: var(--hint);
    text-transform: uppercase; letter-spacing: 0.04em;
  }
  .hero-side .value {
    font-size: 1.4em; font-weight: 700; margin-top: 4px;
  }
  .hero-side .unit {
    font-size: 0.8em; color: var(--hint); margin-top: 2px;
  }
  .hero-side .mini-bar {
    height: 6px; border-radius: 3px; margin: 8px auto 0;
    background: var(--track); overflow: hidden; width: 90%;
  }
  .hero-side .mini-fill {
    height: 100%; background: var(--water);
    border-radius: 3px; width: 0%;
  }
  .coach-card { background: var(--ginger-tint); }
  .coach-card summary {
    cursor: pointer; font-weight: 600; font-size: 1.45em; line-height: 1.1;
    font-family: 'Caveat', cursive; color: var(--ginger); list-style: none;
  }
  .coach-card summary::-webkit-details-marker { display: none; }
  .coach-card summary::after {
    content: '▾'; float: right; color: var(--hint); font-size: 0.85em;
  }
  .coach-card[open] summary::after { content: '▴'; }
  .coach-card .coach-body {
    margin: 8px 0 0; color: var(--text); font-size: 0.9em; line-height: 1.4;
    white-space: pre-wrap;
  }
  .warn-chip {
    display: inline-block; margin-left: 6px; padding: 1px 6px;
    border-radius: 4px; font-size: 0.75em; font-weight: 600;
    background: var(--ginger-soft); color: var(--ginger);
    cursor: pointer; user-select: none;
  }
  .warn-detail {
    margin-top: 4px; padding: 6px 8px; border-radius: 6px;
    background: var(--bg-secondary); font-size: 0.8em; color: var(--hint);
    line-height: 1.4;
  }
  .cal-bars { width: 100%; height: 80px; display: block; }
  .cal-bars rect { rx: 1.5; }
  .cal-bars rect.ok    { fill: var(--ok); }
  .cal-bars rect.warn  { fill: var(--warn); }
  .cal-bars rect.over  { fill: var(--over); }
  .cal-bars rect.empty { fill: var(--track); opacity: 0.5; }
  .weight-chart { width: 100%; height: 120px; display: block; }
  .weight-chart .raw { fill: none; stroke: var(--accent); stroke-width: 1; opacity: 0.4; }
  .weight-chart .avg { fill: none; stroke: var(--accent); stroke-width: 2; }
  .weight-chart .dot { fill: var(--accent); }
  .weight-empty { color: var(--hint); font-size: 0.9em; text-align: center; padding: 18px 8px; }

  .ring-wrap {
    position: relative; width: 140px; height: 140px;
    display: grid; place-items: center;
  }
  .ring-svg { transform: rotate(-90deg); }
  .ring-center {
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; text-align: center;
  }
  .ring-center .big {
    font-size: 1.6em; font-weight: 800; line-height: 1;
  }
  .ring-center .sub {
    margin: 4px 0 0; font-size: 0.75em; color: var(--hint);
  }
  .ring-center .unit {
    margin-top: 2px; font-size: 0.72em; color: var(--hint);
  }

  /* ---------- Macros row ---------- */
  .macro {
    display: flex; align-items: center; gap: 10px; margin: 10px 0;
  }
  .macro-name {
    flex: 0 0 auto; width: 100px; color: var(--text); font-size: 0.9em;
  }
  .macro-bar {
    flex: 1 1 auto; height: 8px; background: var(--track);
    border-radius: 4px; overflow: hidden; min-width: 40px;
  }
  .macro-fill { height: 100%; background: var(--button); border-radius: 4px; }
  .macro-fill.ok   { background: var(--ok); }
  .macro-fill.warn { background: var(--warn); }
  .macro-fill.over { background: var(--over); }
  .macro-val {
    flex: 0 0 auto; color: var(--text); font-size: 0.82em;
    font-weight: 500; white-space: nowrap; font-variant-numeric: tabular-nums;
  }

  .summary-text {
    margin: 0; font-size: 0.92em; line-height: 1.5; color: var(--text);
  }
  .summary-text .muted { color: var(--hint); }

  /* Meals tab: hero summary card */
  .meals-summary-card { text-align: center; padding: 16px 14px; }
  /* F-12.5 share-card on overview tab */
  .share-card { padding: 16px 14px 14px; }
  .share-card h2 { margin: 0 0 8px; }
  .share-blurb { margin: 0 0 12px; font-size: 0.95em; line-height: 1.4;
                 color: var(--hint); }
  .share-card button { width: 100%; padding: 13px 18px; font-size: 1.05em;
                       font-weight: 600; margin-top: 0; border: 0;
                       border-radius: 999px; font-family: inherit; cursor: pointer;
                       background: var(--button); color: var(--button-text); }
  .share-card button[disabled] { opacity: 0.55; cursor: default; }
  .share-status { margin-top: 10px; font-size: 0.9em; min-height: 1.1em;
                  text-align: center;
                  color: var(--hint); }
  .share-status.ok  { color: var(--ginger); }
  .share-status.err { color: var(--destructive); }
  .meals-summary-head {
    font-size: 0.85em; color: var(--hint);
    text-transform: uppercase; letter-spacing: 0.04em;
  }
  .meals-summary-big {
    margin-top: 6px;
    display: flex; align-items: baseline; justify-content: center; gap: 8px;
  }
  .meals-summary-kcal {
    font-size: 2.4em; font-weight: 800; line-height: 1; color: var(--text);
  }
  .meals-summary-kcal-of { color: var(--hint); font-size: 0.95em; }
  .meals-summary-pct {
    margin-top: 6px; color: var(--hint); font-size: 0.9em;
  }
  .meals-summary-bar {
    height: 8px; border-radius: 4px; margin-top: 12px;
    background: var(--track); overflow: hidden;
  }
  .meals-summary-fill {
    height: 100%; border-radius: 4px;
    background: linear-gradient(90deg, var(--ginger-deep), var(--ginger-fill));
    transition: width 0.3s ease;
  }
  .meals-summary-macros { color: var(--hint); font-size: 0.9em; margin-top: 10px; }

  /* ---------- Meals list ---------- */
  .meal-group { margin-top: 4px; }
  .meal-group h3 {
    margin: 12px 0 6px; font-size: 1.05em; font-weight: 500;
    font-family: 'Literata', Georgia, serif; font-style: italic;
    color: var(--text);
  }
  .meal-empty { color: var(--hint); font-size: 0.88em; padding: 6px 0; }
  .meal-row {
    display: grid; grid-template-columns: 1fr auto auto;
    gap: 10px; align-items: baseline;
    padding: 10px 0; border-bottom: 1px solid var(--separator);
  }
  .meal-row:last-child { border-bottom: none; }
  .meal-desc { overflow: hidden; text-overflow: ellipsis; }
  .meal-kcal { font-variant-numeric: tabular-nums; font-weight: 600; }
  .meal-pct { color: var(--hint); font-size: 0.82em; font-variant-numeric: tabular-nums; }
  .meal-macros {
    color: var(--hint); font-size: 0.82em;
    font-variant-numeric: tabular-nums;
    margin-top: 3px;
  }

  /* ---------- Profile tab ---------- */
  .id-grid {
    display: grid; grid-template-columns: 1fr 1fr; gap: 8px 14px;
    font-size: 0.92em;
  }
  .id-grid .k { color: var(--hint); }
  .id-grid .v { font-weight: 600; text-align: right; }

  .streak-pill {
    display: inline-block; padding: 6px 12px;
    background: var(--ginger-soft); color: var(--ginger); border-radius: 999px;
    font-weight: 600; font-size: 0.92em;
  }

  /* ---------- Bottom nav ---------- */
  .bottom-nav {
    position: fixed; left: 0; right: 0; bottom: 0;
    display: grid; grid-template-columns: repeat(3, 1fr);
    background: var(--bg-section);
    border-top: 1px solid var(--separator);
    padding: 6px 6px calc(6px + env(safe-area-inset-bottom, 0));
    z-index: 10;
  }
  .bottom-nav button {
    background: transparent; border: none; color: var(--hint);
    display: flex; flex-direction: column; align-items: center; gap: 2px;
    padding: 6px 4px; cursor: pointer; font-family: inherit; font-size: 0.72em;
    border-radius: 10px;
  }
  .bottom-nav button.active {
    color: var(--ginger); font-weight: 600;
  }
  .bottom-nav button.active .nav-icon {
    background: var(--ginger-soft); border-radius: 999px;
    box-shadow: 0 0 0 1px var(--ginger-fill) inset;
  }
  .bottom-nav .nav-icon { font-size: 1.25em; line-height: 1; padding: 4px 14px; }

  .muted-note {
    color: var(--hint); font-size: 0.8em; text-align: center; margin-top: 10px;
  }

  .hint-line { color: var(--hint); font-size: 0.88em; margin: 8px 0 0; }

  /* Stream J: growth cards */
  .day-cell.locked { opacity: 0.55; }
  .day-cell.locked .num::after { content: " \1F512"; font-size: 0.6em; }
  .g-card p { margin: 6px 0; line-height: 1.4; }
  .g-btns { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .g-btns button, .g-btn {
    background: var(--button); color: var(--button-text); border: 0;
    border-radius: 999px; padding: 11px 18px; font-size: 0.95em; font-weight: 600;
    font-family: inherit; cursor: pointer;
  }
  .g-btns button.secondary { background: transparent; color: var(--link); border: 1px solid var(--separator); }
  .g-btns button[disabled] { opacity: 0.5; }
  .g-status { color: var(--hint); font-size: 0.85em; min-height: 1.2em; margin-top: 6px; }
  .g-status.ok { color: var(--accent); }
  .g-status.err { color: var(--destructive); }
  .g-link { word-break: break-all; color: var(--link); font-size: 0.9em; }
  .g-terms { color: var(--hint); font-size: 0.85em; }
  #gLocked { border: 1px solid var(--separator); }
</style>
</head>
<body>

<div class="spinner-wrap">
  <div class="brand"><span class="brand-word">kuswise<i>.</i></span><span class="brand-kus" aria-hidden="true"></span></div>
  <div class="spinner-row" id="spinnerRow"></div>
</div>

<main>
__GROWTH_TOP__
  <section id="tab-overview">
    <div class="hero">
      <div class="hero-side">
        <div class="label">__LABEL_WATER__</div>
        <div class="value" id="waterValue">__LABEL_WATER_UNITS__</div>
        <div class="unit" id="waterPct">0 %</div>
        <div class="mini-bar"><div class="mini-fill" id="waterBar"></div></div>
      </div>
      <div class="ring-wrap">
        <svg class="ring-svg" width="140" height="140" viewBox="0 0 140 140">
          <circle cx="70" cy="70" r="60" fill="none"
                  stroke="var(--ring-bg)" stroke-width="12"></circle>
          <circle id="calRing" cx="70" cy="70" r="60" fill="none"
                  stroke="var(--ginger-fill)" stroke-width="12"
                  stroke-linecap="round"
                  stroke-dasharray="377" stroke-dashoffset="377"></circle>
        </svg>
        <div class="ring-center">
          <div class="big" id="calEaten">0</div>
          <div class="sub" id="calSub">—</div>
          <div class="unit" id="calPct">0 %</div>
        </div>
      </div>
      <div class="hero-side">
        <div class="label">__LABEL_CAL_REMAINING__</div>
        <div class="value" id="calRemaining">0</div>
        <div class="unit">__LABEL_CAL_REMAINING_UNIT__</div>
      </div>
    </div>

    <details class="card coach-card" id="coachCard" hidden>
      <summary id="coachTitle">__LABEL_COACH_TITLE__</summary>
      <p class="coach-body" id="coachBody">—</p>
    </details>

    <div class="card">
      <h2>__LABEL_MACRO_H2__</h2>
      <div class="macro">
        <span class="macro-name">__LABEL_MACRO_PROTEIN__</span>
        <div class="macro-bar"><div id="pFill" class="macro-fill"></div></div>
        <b class="macro-val" id="pVal">—</b>
      </div>
      <div class="macro">
        <span class="macro-name">__LABEL_MACRO_CARBS__</span>
        <div class="macro-bar"><div id="cFill" class="macro-fill"></div></div>
        <b class="macro-val" id="cVal">—</b>
      </div>
      <div class="macro">
        <span class="macro-name">__LABEL_MACRO_FAT__</span>
        <div class="macro-bar"><div id="fFill" class="macro-fill"></div></div>
        <b class="macro-val" id="fVal">—</b>
      </div>
      <div class="macro">
        <span class="macro-name">__LABEL_MACRO_FIBER__</span>
        <div class="macro-bar"><div id="fbFill" class="macro-fill"></div></div>
        <b class="macro-val" id="fbVal">—</b>
      </div>
      <div class="macro">
        <span class="macro-name">__LABEL_MACRO_SUGAR__</span>
        <div class="macro-bar"><div id="sgFill" class="macro-fill"></div></div>
        <b class="macro-val" id="sgVal">—</b>
      </div>
    </div>

    <div class="card cal-bars-card">
      <h2>__LABEL_CAL_BARS_TITLE__</h2>
      <svg class="cal-bars" id="calBarsSvg" viewBox="0 0 300 80" preserveAspectRatio="none"></svg>
    </div>

    <div class="card summary-card">
      <h2>__LABEL_SUMMARY__</h2>
      <p class="summary-text" id="daySummary">—</p>
    </div>

    <div class="card share-card">
      <h2>__LABEL_SHARE_H2__</h2>
      <p class="share-blurb">__LABEL_SHARE_BLURB__</p>
      <button type="button" id="shareBtn">__LABEL_SHARE_BTN__</button>
__GROWTH_SHARE__
      <div class="share-status" id="shareStatus"></div>
    </div>
  </section>

  <section id="tab-meals" hidden>
    <div class="card meals-summary-card">
      <div class="meals-summary-head" id="mealsDateHeader">__LABEL_MEALS_H2__</div>
      <div class="meals-summary-big">
        <span class="meals-summary-kcal" id="sumKcal">0</span>
        <span class="meals-summary-kcal-of" id="sumKcalOfLabel">—</span>
      </div>
      <div class="meals-summary-pct" id="sumPct">0%</div>
      <div class="meals-summary-bar"><div class="meals-summary-fill" id="sumFill"></div></div>
      <div class="meals-summary-macros" id="sumMacros">—</div>
    </div>
    <div class="card">
      <div id="mealsList"><p class="meal-empty">__LABEL_MEALS_LOADING__</p></div>
      <p class="hint-line">__LABEL_MEALS_HINT__</p>
    </div>
  </section>

  <section id="tab-profile" hidden>
__GROWTH_PROFILE__
    <div class="card">
      <h2>__LABEL_PROFILE_H2__</h2>
      <div class="id-grid" id="profileGrid"></div>
    </div>

    <div class="card">
      <h2>__LABEL_DAILY_TARGETS__</h2>
      <div class="id-grid" id="targetsGrid"></div>
    </div>

    <div class="card">
      <h2>__LABEL_ALLTIME_AVG__</h2>
      <div id="averagesBody"></div>
    </div>

    <div class="card">
      <h2>__LABEL_ADHERENCE__</h2>
      <div id="adherenceBody"></div>
    </div>

    <div class="card" id="streakCard" hidden>
      <h2>__LABEL_STREAK_H2__</h2>
      <span class="streak-pill" id="streakValue">__LABEL_STREAK_PILL_ZERO__</span>
    </div>

    <div class="card" id="weightChartCard">
      <h2>__LABEL_WEIGHT_CHART_TITLE__</h2>
      <svg class="weight-chart" id="weightChartSvg" viewBox="0 0 300 120" preserveAspectRatio="none"></svg>
      <p class="weight-empty" id="weightChartEmpty" hidden>—</p>
    </div>
  </section>
</main>

<nav class="bottom-nav" id="bottomNav">
  <button type="button" class="active" data-tab="overview">
    <span class="nav-icon">🏠</span><span>__LABEL_NAV_OVERVIEW__</span>
  </button>
  <button type="button" data-tab="meals">
    <span class="nav-icon">🍽️</span><span>__LABEL_NAV_MEALS__</span>
  </button>
  <button type="button" data-tab="profile">
    <span class="nav-icon">👤</span><span>__LABEL_NAV_PROFILE__</span>
  </button>
</nav>

<script type="application/json" id="__data__">__DATA_JSON__</script>
<script nonce="__NONCE__">
  var TG = (window.Telegram && window.Telegram.WebApp) || null;
  var DATA = JSON.parse(document.getElementById('__data__').textContent);
  var BOT_URL = DATA.bot_url || '';
  var HISTORY_MAX_DAYS = DATA.history_max_days || 90;
  // Stream J: free plan — days older than this are kept but locked.
  var HISTORY_LOCK_DAYS = DATA.history_lock_days || 0;
  window.KW = window.KW || {};

  // Per-day cache: date -> day_blob ({date, log:{calories,protein,carbs,fat,meal_count}, meals:[], water_ml})
  var dayCache = {};
  dayCache[DATA.today] = DATA.today_blob;

  // Aggregate cache: date -> {calories, protein, carbs, fat, has_meals}
  var aggregates = DATA.history || {};

  // Current selections
  var selectedDate = DATA.selected_date || DATA.today;
  var weekAnchor;  // date of Monday of the currently visible week
  var activeTab = 'overview';

  // --- Theme application ---
  function applyTheme() {
    var tp = (TG && TG.themeParams) || {};
    for (var k in tp) {
      if (tp.hasOwnProperty(k)) {
        document.documentElement.style.setProperty(
          '--tg-theme-' + k.replace(/_/g,'-'), tp[k]);
      }
    }
    var scheme = (TG && TG.colorScheme) || 'dark';
    document.documentElement.dataset.theme = scheme;
    // Paint Telegram's own header and background in the KusWise colours.
    var bg = scheme === 'light' ? '#F6F0E5' : '#111214';
    try { TG.setHeaderColor(bg); TG.setBackgroundColor(bg); } catch (e) {}
    try { TG.setBottomBarColor(scheme === 'light' ? '#FFFAF0' : '#1C1D20'); } catch (e) {}
  }
  applyTheme();
  if (TG) {
    try { TG.ready(); } catch(e) {}
    try { TG.expand(); } catch(e) {}
    try { TG.onEvent('themeChanged', applyTheme); } catch(e) {}
  }

  // --- Date helpers ---
  function toISO(d) {
    var y = d.getFullYear();
    var m = ('0' + (d.getMonth() + 1)).slice(-2);
    var day = ('0' + d.getDate()).slice(-2);
    return y + '-' + m + '-' + day;
  }
  function fromISO(s) {
    var parts = s.split('-');
    return new Date(+parts[0], +parts[1] - 1, +parts[2]);
  }
  function startOfWeek(d) {
    // Monday as the first day
    var nd = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    var day = nd.getDay(); // 0 Sun .. 6 Sat
    var diff = (day + 6) % 7;
    nd.setDate(nd.getDate() - diff);
    return nd;
  }
  function addDays(d, n) {
    var nd = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    nd.setDate(nd.getDate() + n);
    return nd;
  }

  var todayDate = fromISO(DATA.today);
  var minDate = addDays(todayDate, -HISTORY_MAX_DAYS);
  var lockDate = HISTORY_LOCK_DAYS ? addDays(todayDate, -(HISTORY_LOCK_DAYS - 1)) : null;
  function isLocked(iso) { return !!lockDate && fromISO(iso) < lockDate; }
  weekAnchor = startOfWeek(fromISO(selectedDate));

  // --- Spinner rendering ---
  var L = __JS_LABELS__;
  var LANG = '__LANG__';
  function fmt(s, vars) {
    if (!s) return '';
    if (!vars) return s;
    return s.replace(/\{(\w+)\}/g, function(_, k) {
      return vars[k] !== undefined ? vars[k] : ('{' + k + '}');
    });
  }
  var DOW_UA = [L.dow_mon, L.dow_tue, L.dow_wed, L.dow_thu, L.dow_fri, L.dow_sat, L.dow_sun];
  var MONTH_UA = [L.month_jan, L.month_feb, L.month_mar, L.month_apr, L.month_may, L.month_jun,
                  L.month_jul, L.month_aug, L.month_sep, L.month_oct, L.month_nov, L.month_dec];

  function renderSpinner() {
    var row = document.getElementById('spinnerRow');
    row.innerHTML = '';
    for (var i = 0; i < 7; i++) {
      var d = addDays(weekAnchor, i);
      var iso = toISO(d);
      var isToday = iso === DATA.today;
      var isSelected = iso === selectedDate;
      var isFuture = d > todayDate;
      var isTooOld = d < minDate;

      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'day-cell';
      if (isToday) btn.classList.add('today');
      if (isSelected) btn.classList.add('selected');
      btn.disabled = isFuture || isTooOld;
      if (!btn.disabled && isLocked(iso)) btn.classList.add('locked');
      var label = isToday ? L.today_label : DOW_UA[i];
      btn.innerHTML = '<span class="dow">' + label + '</span>' +
                      '<span class="num">' + d.getDate() + '</span>';
      (function(iso2){
        btn.addEventListener('click', function(){ selectDate(iso2); });
      })(iso);
      row.appendChild(btn);
    }
  }

  // Swipe navigation on the spinner row (horizontal drag → ±1 week).
  (function(){
    var wrap = document.querySelector('.spinner-wrap');
    if (!wrap) return;
    var startX = null, startY = null;
    wrap.addEventListener('touchstart', function(e){
      if (e.touches.length !== 1) return;
      startX = e.touches[0].clientX;
      startY = e.touches[0].clientY;
    }, {passive: true});
    wrap.addEventListener('touchend', function(e){
      if (startX == null) return;
      var t = e.changedTouches[0];
      var dx = t.clientX - startX;
      var dy = t.clientY - startY;
      startX = startY = null;
      if (Math.abs(dx) < 50 || Math.abs(dx) < Math.abs(dy)) return;
      if (dx < 0) {
        var next = addDays(weekAnchor, 7);
        if (next > todayDate) return;
        weekAnchor = next;
      } else {
        var prev = addDays(weekAnchor, -7);
        weekAnchor = (prev < minDate) ? startOfWeek(minDate) : prev;
      }
      renderSpinner();
    }, {passive: true});
  })();

  // --- Tab switching ---
  function setTab(tab) {
    activeTab = tab;
    var tabs = ['overview', 'meals', 'profile'];
    tabs.forEach(function(t){
      var el = document.getElementById('tab-' + t);
      if (el) el.hidden = (t !== tab);
    });
    document.querySelectorAll('#bottomNav button').forEach(function(b){
      b.classList.toggle('active', b.dataset.tab === tab);
    });
    // Profile tab doesn't need the spinner; hide to save space.
    document.querySelector('.spinner-wrap').style.display =
      (tab === 'profile') ? 'none' : '';
    if (tab === 'profile') renderProfile();
    try { history.replaceState(null, '', '#' + tab); } catch(e) {}
  }
  document.querySelectorAll('#bottomNav button').forEach(function(b){
    b.addEventListener('click', function(){ setTab(b.dataset.tab); });
  });

  // --- Share-week button (overview tab) ---
  // Coach note (latest end-of-day summary). Hidden when no row exists.
  (function(){
    var card = document.getElementById('coachCard');
    var rec  = DATA.latest_recommendation;
    if (!card) return;
    if (!rec || !rec.recommendation) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    var titleEl = document.getElementById('coachTitle');
    var bodyEl  = document.getElementById('coachBody');
    if (titleEl) {
      titleEl.textContent = fmt(L.coach_title_with_date, {
        date: formatLongDate(rec.date)
      });
    }
    if (bodyEl) bodyEl.textContent = rec.recommendation;
  })();

  // Posts action=request_recap → server generates the PNG via the same
  // build_user_recap path /recap uses, sends it to the user's chat, and
  // we just close the Mini App so they see it land.
  var shareBtn    = document.getElementById('shareBtn');
  var shareStatus = document.getElementById('shareStatus');
  if (shareBtn) {
    shareBtn.addEventListener('click', function() {
      shareBtn.disabled = true;
      shareStatus.className = 'share-status';
      shareStatus.textContent = L.share_status_preparing;
      var initData = (TG && TG.initData) || '';
      var body = 'action=request_recap&initData=' + encodeURIComponent(initData);
      fetch(window.location.pathname, {
        method: 'POST',
        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
        body: body,
        credentials: 'same-origin'
      }).then(function(r){
        return r.json().catch(function(){ return {ok: false}; });
      }).then(function(j){
        if (j && j.ok) {
          shareStatus.className = 'share-status ok';
          shareStatus.textContent = L.share_status_sent;
          setTimeout(function(){
            try { TG && TG.close(); } catch(e) {}
          }, 900);
        } else {
          shareStatus.className = 'share-status err';
          shareStatus.textContent = L.share_status_failed;
          shareBtn.disabled = false;
        }
      }).catch(function(){
        shareStatus.className = 'share-status err';
        shareStatus.textContent = L.share_status_network;
        shareBtn.disabled = false;
      });
    });
  }

  // --- Day selection + render ---
  function selectDate(iso) {
    selectedDate = iso;
    renderSpinner();
    if (isLocked(iso)) { if (KW.showLocked) KW.showLocked(iso); return; }
    if (KW.hideLocked) KW.hideLocked();
    var blob = dayCache[iso];
    if (blob) {
      renderOverview(blob);
      renderMeals(blob);
    } else {
      fetchDay(iso);
    }
  }

  function fetchDay(iso) {
    // Show a light "loading" state — keep previous numbers, add hint
    var initData = (TG && TG.initData) || '';
    var body = 'action=day_data&date=' + encodeURIComponent(iso) +
               '&initData=' + encodeURIComponent(initData);
    fetch(window.location.pathname, {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: body,
      credentials: 'same-origin'
    }).then(function(r){
      if (r.status === 403 && KW.showLocked) { KW.showLocked(iso); return null; }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function(blob){
      if (blob === null) return;
      if (!blob || blob.error) throw new Error(blob && blob.error || 'bad response');
      dayCache[blob.date] = blob;
      aggregates[blob.date] = {
        calories: blob.log.calories, protein: blob.log.protein,
        carbs: blob.log.carbs, fat: blob.log.fat,
        has_meals: (blob.meals && blob.meals.length > 0)
      };
      if (blob.date === selectedDate) {
        renderOverview(blob);
        renderMeals(blob);
        renderSpinner();
      }
    }).catch(function(e){ console.error('day_data fetch', e); });
  }

  // --- Overview rendering ---
  function macroClass(pct) {
    if (pct > 115) return 'over';
    if (pct >= 85) return 'ok';
    if (pct < 50)  return 'warn';
    return '';
  }

  // Targets for one date: the base norm plus the training-day bonus.
  function isTrainingDay(iso) {
    var tr = DATA.training || {};
    if (!iso || !tr.kcal) return false;
    if (tr.marks && Object.prototype.hasOwnProperty.call(tr.marks, iso)) return !!tr.marks[iso];
    var wd = (fromISO(iso).getDay() + 6) % 7;   // Monday = 0, as on the server
    return (tr.days || []).indexOf(wd) !== -1;
  }
  function targetsFor(iso) {
    var base = DATA.targets || {};
    if (!isTrainingDay(iso)) return base;
    var tr = DATA.training, out = {};
    for (var k in base) { if (Object.prototype.hasOwnProperty.call(base, k)) out[k] = base[k]; }
    out.calories = (base.calories || 0) + tr.kcal;
    out.carbs = (base.carbs || 0) + (tr.carbs || 0);
    out.protein = (base.protein || 0) + (tr.protein || 0);
    return out;
  }

  function renderOverview(blob) {
    var t = targetsFor(blob.date);
    var log = blob.log;
    var cal = log.calories || 0;
    var p = log.protein || 0, c = log.carbs || 0, f = log.fat || 0;
    var calTarget = t.calories || 1;
    var waterTarget = t.water_ml || 2000;
    var waterMl = blob.water_ml || 0;

    // Calorie ring
    var pct = Math.max(0, Math.min(1, cal / calTarget));
    var circumference = 2 * Math.PI * 60;
    document.getElementById('calRing').setAttribute(
      'stroke-dasharray', circumference.toFixed(1));
    document.getElementById('calRing').setAttribute(
      'stroke-dashoffset', (circumference * (1 - pct)).toFixed(1));
    var localeStr = LANG === 'uk' ? 'uk-UA' : 'en-US';
    document.getElementById('calEaten').textContent = Math.round(cal).toLocaleString(localeStr);
    document.getElementById('calPct').textContent = Math.round(pct * 100) + ' %';
    // Render the calorie subtitle (e.g. "of 2400 kcal") with the goal value
    // baked in. Setting innerHTML here also (re)creates the inner #calGoal
    // span, so we must NOT touch #calGoal before this line — Phase F bug.
    var calSubEl = document.getElementById('calSub');
    if (calSubEl) {
      calSubEl.innerHTML = fmt(L.cal_subtitle, {goal: '<span id="calGoal">' + calTarget.toLocaleString(localeStr) + '</span>'});
    }

    // Remaining calories
    var remaining = Math.max(0, calTarget - cal);
    document.getElementById('calRemaining').textContent = Math.round(remaining).toLocaleString(localeStr);

    // Water
    var decSep = LANG === 'uk' ? ',' : '.';
    var waterL = (waterMl / 1000).toFixed(2).replace('.', decSep);
    var waterTargetL = (waterTarget / 1000).toFixed(1).replace('.', decSep);
    document.getElementById('waterValue').textContent = waterL + ' / ' + waterTargetL + ' ' + L.unit_l;
    var waterPctRaw = waterTarget > 0 ? Math.min(1, waterMl / waterTarget) : 0;
    document.getElementById('waterPct').textContent = Math.round(waterPctRaw * 100) + ' %';
    document.getElementById('waterBar').style.width = (waterPctRaw * 100).toFixed(1) + '%';

    // Macros
    function setMacro(fillId, valId, value, target) {
      var tgt = target || 1;
      var ratio = Math.max(0, Math.min(1.2, value / tgt));
      var pct = ratio * 100;
      var fill = document.getElementById(fillId);
      fill.style.width = Math.min(100, pct).toFixed(1) + '%';
      fill.className = 'macro-fill ' + macroClass((value / tgt) * 100);
      document.getElementById(valId).textContent =
        Math.round(value) + ' / ' + Math.round(tgt) + ' ' + L.unit_g;
    }
    setMacro('pFill', 'pVal', p, t.protein);
    setMacro('cFill', 'cVal', c, t.carbs);
    setMacro('fFill', 'fVal', f, t.fat);

    // Fiber: server-computed 14 g per 1000 kcal (USDA), clamped 20-45 g.
    // Bar fills toward 100% — positive macro, classify like protein.
    var fb = log.fiber || 0;
    var fbTarget = t.fiber_g || 28;
    setMacro('fbFill', 'fbVal', fb, fbTarget);
    // Sugar: server-computed AHA cap (25 g female / 36 g male).
    // Bar fills toward the cap; turns red once exceeded.
    var sg = log.sugar || 0;
    var sgTarget = t.sugar_g || 36;
    var sgFill = document.getElementById('sgFill');
    var sgVal  = document.getElementById('sgVal');
    if (sgFill && sgVal) {
      var sgRatio = Math.max(0, Math.min(1.2, sg / sgTarget));
      sgFill.style.width = Math.min(100, sgRatio * 100).toFixed(1) + '%';
      var sgPct = (sg / sgTarget) * 100;
      sgFill.className = 'macro-fill ' + (sgPct > 100 ? 'over' : (sgPct > 75 ? 'warn' : 'ok'));
      sgVal.textContent = Math.round(sg) + ' / ' + Math.round(sgTarget) + ' ' + L.unit_g;
    }

    renderSummary(blob);
    renderCalBars();
  }

  function renderCalBars() {
    var svg = document.getElementById('calBarsSvg');
    if (!svg) return;
    var aggregates = DATA.history || {};
    var todayISO = DATA.today;
    var target = (DATA.targets && DATA.targets.calories) || 2000;
    // Enumerate the last 30 dates (sparse-dict iteration pitfall — REV #4).
    var days = [];
    var d = fromISO(todayISO);
    for (var i = 0; i < 30; i++) {
      var iso = toISO(d);
      var row = aggregates[iso] || {has_meals: false, calories: 0};
      days.push({iso: iso, has_meals: !!row.has_meals, cal: row.calories || 0});
      d = addDays(d, -1);
    }
    days.reverse();
    var w = 300, h = 80, gap = 1.5;
    var barW = (w - gap * (days.length - 1)) / days.length;
    var rects = '';
    for (var j = 0; j < days.length; j++) {
      var day = days[j];
      var cls;
      if (!day.has_meals) cls = 'empty';
      else {
        var pct = target > 0 ? (day.cal / target) * 100 : 0;
        if (pct >= 130 || pct < 70) cls = 'over';
        else if (pct >= 90 && pct <= 110) cls = 'ok';
        else cls = 'warn';
      }
      var bh = day.has_meals
        ? Math.max(2, Math.min(h, (day.cal / Math.max(target * 1.3, 1)) * h))
        : 2;
      var x = j * (barW + gap);
      var y = h - bh;
      rects += '<rect class="' + cls + '" x="' + x.toFixed(2) +
               '" y="' + y.toFixed(2) +
               '" width="' + barW.toFixed(2) +
               '" height="' + bh.toFixed(2) + '"></rect>';
    }
    svg.innerHTML = rects;
  }

  function renderSummary(blob) {
    var t = targetsFor(blob.date);
    var log = blob.log;
    var cal = log.calories || 0;
    var p = log.protein || 0, c = log.carbs || 0, f = log.fat || 0;
    var mc = log.meal_count || 0;
    var calTarget = t.calories || 1;
    var waterMl = blob.water_ml || 0;
    var isToday = (blob.date === DATA.today);

    var calPct = Math.round((cal / calTarget) * 100);
    var diff = Math.round(cal - calTarget);
    var parts = [];

    var localeStr2 = LANG === 'uk' ? 'uk-UA' : 'en-US';
    var decSep2 = LANG === 'uk' ? ',' : '.';
    if (mc === 0) {
      parts.push(isToday ? L.summary_empty_today : L.summary_empty_other);
    } else {
      if (calPct > 115) {
        parts.push(fmt(L.summary_cal_over, {pct: calPct, diff: Math.abs(diff).toLocaleString(localeStr2)}));
      } else if (calPct >= 85) {
        parts.push(fmt(L.summary_cal_ok, {pct: calPct}));
      } else if (calPct >= 50) {
        parts.push(fmt(L.summary_cal_under, {pct: calPct, tail: (isToday ? L.summary_under_today_tail : '.')}));
      } else {
        parts.push(fmt(L.summary_cal_low, {pct: calPct}));
      }

      // Find the most-off macro (largest |pct-100|) and comment on it.
      var macros = [
        {name: L.macro_proteins, val: p, target: t.protein},
        {name: L.macro_carbs_g,  val: c, target: t.carbs},
        {name: L.macro_fats,     val: f, target: t.fat},
      ];
      var worst = null, worstOff = 0;
      macros.forEach(function(m){
        if (!m.target) return;
        var pct = (m.val / m.target) * 100;
        var off = Math.abs(pct - 100);
        if (off > worstOff) { worstOff = off; worst = {m: m, pct: pct}; }
      });
      if (worst && worstOff >= 25) {
        var pctR = Math.round(worst.pct);
        var key = worst.pct < 100 ? L.summary_macro_low : L.summary_macro_high;
        parts.push(fmt(key, {macro: worst.m.name, pct: pctR}));
      }

      parts.push('<span class="muted">' + fmt(L.summary_meals_water, {meals: mc, water: (waterMl / 1000).toFixed(2).replace('.', decSep2)}) + '</span>');
    }

    document.getElementById('daySummary').innerHTML = parts.join(' ');
  }

  // --- Meals rendering ---
  var MEAL_TYPE_ORDER = ['breakfast', 'lunch', 'dinner', 'snack'];
  var MEAL_TYPE_LABELS = {
    breakfast: L.meal_breakfast,
    lunch:     L.meal_lunch,
    dinner:    L.meal_dinner,
    snack:     L.meal_snack
  };

  function renderMeals(blob) {
    var header = document.getElementById('mealsDateHeader');
    header.textContent = formatLongDate(blob.date);
    var t = targetsFor(blob.date);
    var calTarget = t.calories || 1;
    var log = blob.log || {};
    var list = document.getElementById('mealsList');
    var meals = blob.meals || [];
    var localeStr = LANG === 'uk' ? 'uk-UA' : 'en-US';

    var cal = log.calories || 0;
    var pct = Math.round((cal / calTarget) * 100);
    var fillPct = Math.min(100, Math.max(0, pct));
    document.getElementById('sumKcal').textContent =
      Math.round(cal).toLocaleString(localeStr);
    var ofLabel = document.getElementById('sumKcalOfLabel');
    if (ofLabel) ofLabel.textContent = fmt(L.meals_summary_kcal_of, {target: calTarget.toLocaleString(localeStr)});
    document.getElementById('sumPct').textContent = fmt(L.meals_pct_of_goal, {pct: pct});
    document.getElementById('sumFill').style.width = fillPct + '%';
    document.getElementById('sumMacros').innerHTML =
      '🥩 ' + Math.round(log.protein || 0) + ' ' + L.unit_g + ' · ' +
      '🍞 ' + Math.round(log.carbs || 0) + ' ' + L.unit_g + ' · ' +
      '🥑 ' + Math.round(log.fat || 0) + ' ' + L.unit_g + ' · ' +
      meals.length + ' ' + (LANG === 'uk' ? 'страв' : 'meals');  // noqa: i18n

    if (meals.length === 0) {
      list.innerHTML = '<p class="meal-empty">' + L.meal_empty_other + '</p>';
      return;
    }
    var grouped = {};
    MEAL_TYPE_ORDER.forEach(function(t){ grouped[t] = []; });
    var unknown = [];
    meals.forEach(function(m){
      if (grouped[m.meal_type]) grouped[m.meal_type].push(m);
      else unknown.push(m);
    });

    var html = '';
    function mealRowHTML(m) {
      var pct = calTarget > 0 ? Math.round((m.calories / calTarget) * 100) : 0;
      var warns = (m.allergen_warnings || []).concat(m.crohn_warnings || []);
      var chip = '';
      var detail = '';
      if (warns.length) {
        chip = '<span class="warn-chip" data-mealid="' + esc(m.id) + '">' +
               fmt(L.warn_chip, {n: warns.length}) + '</span>';
        detail = '<div class="warn-detail" id="warn-' + esc(m.id) + '" hidden>' +
                 '<b>' + esc(L.warn_detail_label) + ':</b> ' +
                 warns.map(esc).join(', ') + '</div>';
      }
      var macrosLine =
        L.meal_macro_p + ' ' + Math.round(m.protein_g || 0) + L.unit_g + ' · ' +
        L.meal_macro_c + ' ' + Math.round(m.carbs_g   || 0) + L.unit_g + ' · ' +
        L.meal_macro_f + ' ' + Math.round(m.fat_g     || 0) + L.unit_g + ' · ' +
        L.meal_macro_fi + ' ' + Math.round(m.fiber_g || 0) + L.unit_g + ' · ' +
        L.meal_macro_su + ' ' + Math.round(m.sugar_g || 0) + L.unit_g;
      return '<div class="meal-row">' +
             '<div class="meal-desc">' + esc(m.description) + chip +
               '<div class="meal-macros">' + macrosLine + '</div>' +
             '</div>' +
             '<div class="meal-kcal">' + Math.round(m.calories) + ' ' + L.unit_kcal + '</div>' +
             '<div class="meal-pct">' + pct + ' %</div>' +
             '</div>' + detail;
    }
    MEAL_TYPE_ORDER.forEach(function(t){
      var arr = grouped[t];
      if (arr.length === 0) return;
      html += '<div class="meal-group"><h3>' + MEAL_TYPE_LABELS[t] + '</h3>';
      arr.forEach(function(m){ html += mealRowHTML(m); });
      html += '</div>';
    });
    if (unknown.length) {
      html += '<div class="meal-group"><h3>' + L.meal_other + '</h3>';
      unknown.forEach(function(m){ html += mealRowHTML(m); });
      html += '</div>';
    }
    list.innerHTML = html;
    // Toggle warn-detail when its chip is tapped.
    list.querySelectorAll('.warn-chip').forEach(function(chip){
      chip.addEventListener('click', function(e){
        e.stopPropagation();
        var id = chip.getAttribute('data-mealid');
        var det = document.getElementById('warn-' + id);
        if (det) det.hidden = !det.hidden;
      });
    });
  }

  function esc(s) {
    if (s == null) return '';
    return String(s).replace(/[&<>"']/g, function(c){
      return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c];
    });
  }

  function formatLongDate(iso) {
    var d = fromISO(iso);
    return d.getDate() + ' ' + MONTH_UA[d.getMonth()] + ' ' + d.getFullYear();
  }

  // --- Profile rendering ---
  // Server-side label maps (DATA.goal_ua / DATA.sex_ua) carry the locale-
  // resolved label text; JS just uses the strings already produced by Python.

  function idRow(k, v) {
    return '<div class="k">' + esc(k) + '</div><div class="v">' + esc(v) + '</div>';
  }

  function renderProfile() {
    var p = DATA.profile || {}, t = DATA.targets || {}, a = DATA.adherence || {};
    var grid = document.getElementById('profileGrid');
    var localeStr = LANG === 'uk' ? 'uk-UA' : 'en-US';
    var decSep = LANG === 'uk' ? ',' : '.';
    var rows =
      idRow(L.profile_field_name, DATA.user.first_name || '—') +
      idRow(L.profile_field_age, p.age != null ? p.age + ' ' + L.profile_field_age_unit : '—') +
      idRow(L.profile_field_sex, DATA.sex_ua || '—') +
      idRow(L.profile_field_weight, p.weight_kg != null ? p.weight_kg + ' ' + L.unit_kg : '—') +
      idRow(L.profile_field_height, p.height_cm != null ? p.height_cm + ' ' + L.unit_cm : '—') +
      idRow(L.profile_field_gym, p.gym_per_week != null ? p.gym_per_week + '×' : '—') +
      idRow(L.profile_field_goal, DATA.goal_ua || '—');

    if (p.target_weight_kg != null && (p.goal === 'lose' || p.goal === 'gain')) {
      var togoTxt;
      if (p.weight_kg != null) {
        var delta = Number(p.weight_kg) - Number(p.target_weight_kg);
        var rem = p.goal === 'lose' ? Math.max(0, delta) : Math.max(0, -delta);
        if (rem <= 0.05) {
          togoTxt = fmt(L.profile_target_done, {target: p.target_weight_kg});
        } else {
          var sign = p.goal === 'lose' ? '−' : '+';
          togoTxt = fmt(L.profile_target_togo, {target: p.target_weight_kg, sign: sign, rem: rem.toFixed(1)});
        }
      } else {
        togoTxt = fmt(L.profile_target_plain, {target: p.target_weight_kg});
      }
      rows += idRow(L.profile_target_weight, togoTxt);
    }

    // F-5: Goals projection block (weekly delta + projected date + status).
    var g = p.goals || {};
    if (g.weekly_delta_kg && (p.goal === 'lose' || p.goal === 'gain')) {
      var deltaTxt = fmt(L.profile_weekly_delta_v, {sign: (g.weekly_delta_kg > 0 ? '+' : ''), val: Number(g.weekly_delta_kg).toFixed(2)});
      rows += idRow(L.profile_weekly_delta, deltaTxt);
    }
    if (g.reason === 'ok' && g.projected_date) {
      // Format YYYY-MM-DD → DD.MM.YYYY for display.
      var pd = String(g.projected_date);
      var pdTxt = pd.length === 10
                ? pd.substring(8, 10) + '.' + pd.substring(5, 7) + '.' + pd.substring(0, 4)
                : pd;
      var weeks = g.weeks_to_goal != null ? fmt(L.profile_projection_weeks, {n: Number(g.weeks_to_goal)}) : '';
      rows += idRow(L.profile_projection, pdTxt + weeks);
    }
    if (g.status) {
      var statusTxt = g.status === 'ahead'    ? L.profile_status_ahead
                    : g.status === 'on_track' ? L.profile_status_on_track
                    : g.status === 'behind'   ? L.profile_status_behind
                    : '';
      if (statusTxt) {
        var actualTxt = g.actual_weekly_delta != null
          ? fmt(L.profile_pace_actual, {val: (g.actual_weekly_delta > 0 ? '+' : '') + Number(g.actual_weekly_delta).toFixed(2)})
          : '';
        rows += idRow(L.profile_pace, statusTxt + actualTxt);
      }
    }
    grid.innerHTML = rows;

    var tgEl = document.getElementById('targetsGrid');
    tgEl.innerHTML =
      idRow(L.targets_calories, (t.calories || 0).toLocaleString(localeStr) + ' ' + L.unit_kcal) +
      idRow(L.targets_protein, (t.protein || 0) + ' ' + L.unit_g) +
      idRow(L.targets_carbs, (t.carbs || 0) + ' ' + L.unit_g) +
      idRow(L.targets_fat, (t.fat || 0) + ' ' + L.unit_g) +
      idRow(L.targets_water, ((t.water_ml || 0) / 1000).toFixed(1).replace('.', decSep) + ' ' + L.unit_l);

    var avg = document.getElementById('averagesBody');
    if (!a.logged_days) {
      avg.innerHTML = '<p class="meal-empty">' + L.avg_empty + '</p>';
    } else {
      avg.innerHTML =
        '<div class="macro"><span class="macro-name">🔥 ' + L.unit_kcal + '</span>' +
        '<div class="macro-bar"><div class="macro-fill ok" style="width:' +
          Math.min(100, (a.avg_calories / (t.calories || 1)) * 100).toFixed(1) + '%"></div></div>' +
        '<b class="macro-val">' + Math.round(a.avg_calories || 0) + ' / ' + (t.calories || 0) + '</b></div>' +

        '<div class="macro"><span class="macro-name">' + L.macro_protein + '</span>' +
        '<div class="macro-bar"><div class="macro-fill ok" style="width:' +
          Math.min(100, (a.avg_protein_g / (t.protein || 1)) * 100).toFixed(1) + '%"></div></div>' +
        '<b class="macro-val">' + Math.round(a.avg_protein_g || 0) + ' / ' + (t.protein || 0) + ' ' + L.unit_g + '</b></div>' +

        '<div class="macro"><span class="macro-name">' + L.macro_carbs + '</span>' +
        '<div class="macro-bar"><div class="macro-fill ok" style="width:' +
          Math.min(100, (a.avg_carbs_g / (t.carbs || 1)) * 100).toFixed(1) + '%"></div></div>' +
        '<b class="macro-val">' + Math.round(a.avg_carbs_g || 0) + ' / ' + (t.carbs || 0) + ' ' + L.unit_g + '</b></div>' +

        '<div class="macro"><span class="macro-name">' + L.macro_fat + '</span>' +
        '<div class="macro-bar"><div class="macro-fill ok" style="width:' +
          Math.min(100, (a.avg_fat_g / (t.fat || 1)) * 100).toFixed(1) + '%"></div></div>' +
        '<b class="macro-val">' + Math.round(a.avg_fat_g || 0) + ' / ' + (t.fat || 0) + ' ' + L.unit_g + '</b></div>' +

        '<p class="muted-note">' + fmt(L.avg_subtitle, {n: a.logged_days}) + '</p>';
    }

    var adh = document.getElementById('adherenceBody');
    if (!a.logged_days || a.logged_days < 3) {
      adh.innerHTML = '<p class="meal-empty">' + L.adherence_empty + '</p>';
    } else {
      adh.innerHTML =
        adherenceRow('🔥 ' + L.targets_calories, a.calories_avg_pct) +
        adherenceRow(L.macro_protein, a.protein_avg_pct) +
        adherenceRow(L.macro_carbs,   a.carbs_avg_pct) +
        adherenceRow(L.macro_fat,     a.fat_avg_pct);
    }

    var streakCard = document.getElementById('streakCard');
    var line = DATA.streak_line;
    if (line) {
      streakCard.hidden = false;
      document.getElementById('streakValue').textContent = line;
    } else {
      streakCard.hidden = true;
    }

    renderWeightChart();
  }

  function renderWeightChart() {
    var svg = document.getElementById('weightChartSvg');
    var empty = document.getElementById('weightChartEmpty');
    if (!svg || !empty) return;
    var hist = (DATA.weight_history || []).slice();
    if (hist.length < 3) {
      svg.innerHTML = '';
      svg.style.display = 'none';
      empty.textContent = L.weight_chart_empty;
      empty.hidden = false;
      return;
    }
    svg.style.display = '';
    empty.hidden = true;

    // Sort oldest-first by recorded_at (ISO string compare works).
    hist.sort(function(a, b){
      return String(a.recorded_at) < String(b.recorded_at) ? -1 : 1;
    });

    var w = 300, h = 120, pad = 6;
    var weights = hist.map(function(r){ return r.weight_kg; });
    var minW = Math.min.apply(null, weights);
    var maxW = Math.max.apply(null, weights);
    if (maxW - minW < 0.5) { minW -= 0.5; maxW += 0.5; }
    var n = hist.length;
    function xAt(i)    { return pad + (i / Math.max(n - 1, 1)) * (w - 2 * pad); }
    function yAt(kg)   { return pad + (1 - (kg - minW) / (maxW - minW)) * (h - 2 * pad); }

    // Raw line
    var rawPts = hist.map(function(r, i){ return xAt(i).toFixed(1) + ',' + yAt(r.weight_kg).toFixed(1); }).join(' ');
    // 7-point trailing rolling average
    var avgPts = [];
    for (var i = 0; i < n; i++) {
      var lo = Math.max(0, i - 6);
      var sum = 0, count = 0;
      for (var j = lo; j <= i; j++) { sum += weights[j]; count++; }
      avgPts.push(xAt(i).toFixed(1) + ',' + yAt(sum / count).toFixed(1));
    }
    var dots = hist.map(function(r, i){
      return '<circle class="dot" cx="' + xAt(i).toFixed(1) +
             '" cy="' + yAt(r.weight_kg).toFixed(1) +
             '" r="1.5"></circle>';
    }).join('');
    svg.innerHTML =
      '<polyline class="raw" points="' + rawPts + '"></polyline>' +
      '<polyline class="avg" points="' + avgPts.join(' ') + '"></polyline>' +
      dots;
  }

  function adherenceRow(label, pct) {
    // pct is the user's average daily total as % of goal.
    // Color band: closer to 100 = greener. The goal IS 100%, so deviation
    // in either direction is worse — symmetric around 100, not a 0→100 ramp.
    //   green (ok):   90-110 (within ±10% of goal)
    //   amber (warn): 75-90 or 110-125
    //   red (over):   under 75 or over 125
    // The bar fill is clamped to 100 so over-target values don't overflow
    // the bar visually; the numeric label still shows the real percentage.
    var val = pct == null ? 0 : pct;
    var dist = Math.abs(val - 100);
    var cls = dist <= 10 ? 'ok' : (dist <= 25 ? 'warn' : 'over');
    var barWidth = Math.min(Math.max(val, 0), 100);
    return '<div class="macro"><span class="macro-name">' + esc(label) + '</span>' +
           '<div class="macro-bar"><div class="macro-fill ' + cls +
             '" style="width:' + barWidth + '%"></div></div>' +
           '<b class="macro-val">' + val + ' %</b></div>';
  }

  // --- Refresh today's data when returning to the tab ---
  document.addEventListener('visibilitychange', function(){
    if (!document.hidden) {
      // Invalidate today's cached blob and refetch if we're viewing today.
      delete dayCache[DATA.today];
      if (selectedDate === DATA.today) fetchDay(DATA.today);
    }
  });

  // --- Boot ---
  if (location.hash === '#meals')   setTab('meals');
  else if (location.hash === '#profile') setTab('profile');
  else setTab('overview');
  renderSpinner();
  renderOverview(DATA.today_blob);
  renderMeals(DATA.today_blob);
</script>
__GROWTH_SCRIPT__
</body></html>"""
