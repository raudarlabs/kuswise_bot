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

    def fake_data(user, locale="en"):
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
