"""Admin billing page: revenue, active Premium, churn, refunds, support.

Stream D. Same protection as ``api/admin_stats.py``: HTTP Basic Auth
(``ADMIN_USERNAME`` / ``ADMIN_PASSWORD``) or ``Authorization: Bearer
<ADMIN_PASSWORD>``, fails closed when unset; state-changing POSTs also need
a same-origin ``Origin`` header; per-response CSP nonce for the one inline
script.

GET  /api/admin_billing               the report
GET  /api/admin_billing?reconcile=1   + compare with getStarTransactions
POST /api/admin_billing  (JSON)       actions: refund, gift, gift_launch,
                                      reply, close
"""
from __future__ import annotations

import base64
import hmac
import html
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import billing  # noqa: E402
from lib import i18n as i18n_mod  # noqa: E402
from lib.config import ADMIN_PASSWORD, ADMIN_USERNAME  # noqa: E402
from lib.database import get_conn, get_profile, init_db  # noqa: E402
from lib.log import error, http_handler, setup_sentry  # noqa: E402
from lib.telegram_helpers import send_message  # noqa: E402

setup_sentry("admin_billing")

USD_PER_STAR = 0.013  # developer payout rate, Telegram terms 6.2.4 (PLATFORM_CHECKS §1)

_STATIC_SECURITY_HEADERS = [
    ("Strict-Transport-Security", "max-age=63072000; includeSubDomains"),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), interest-cohort=()"),
    ("Cache-Control", "no-store"),
]


def _csp(nonce: str) -> str:
    return (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"script-src 'nonce-{nonce}'; connect-src 'self'; "
        "form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
    )


def _authorized(headers) -> bool:
    """Basic Auth or Bearer ADMIN_PASSWORD; constant-time; fails closed."""
    if not (ADMIN_USERNAME and ADMIN_PASSWORD):
        return False
    auth = headers.get("Authorization", "") or ""
    if not auth:
        return False
    if hmac.compare_digest(auth.encode("utf-8"), f"Bearer {ADMIN_PASSWORD}".encode("utf-8")):
        return True
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:], validate=True).decode("utf-8", errors="replace")
        except Exception:
            return False
        username, _, password = decoded.partition(":")
        return bool(
            username and password
            and hmac.compare_digest(username, ADMIN_USERNAME)
            and hmac.compare_digest(password, ADMIN_PASSWORD)
        )
    return False


def _same_origin(headers) -> bool:
    origin = headers.get("Origin", "")
    host = headers.get("Host", "")
    return bool(origin and host and origin == f"https://{host}")


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def _scalar(cur, sql: str, params: tuple = ()) -> int:
    cur.execute(sql, params)
    row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def collect_stats(conn, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    grace = timedelta(hours=billing.GRACE_HOURS)
    out: dict = {"now": now}
    with conn.cursor() as cur:
        for label, since in (("7d", now - timedelta(days=7)), ("30d", now - timedelta(days=30)),
                             ("all", datetime(2000, 1, 1, tzinfo=timezone.utc))):
            cur.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_amount), 0), "
                "COALESCE(SUM(total_amount) FILTER (WHERE refunded_at IS NOT NULL), 0), "
                "COUNT(DISTINCT user_id) "
                "FROM billing_payments WHERE created_at >= %s AND currency = 'XTR'",
                (since,),
            )
            n, gross, refunded, payers = cur.fetchone()
            out[f"rev_{label}"] = {
                "payments": int(n), "gross": int(gross), "refunded": int(refunded),
                "net": int(gross) - int(refunded), "payers": int(payers),
            }
        cur.execute(
            "SELECT plan, COUNT(*), COALESCE(SUM(total_amount), 0) FROM billing_payments "
            "WHERE refunded_at IS NULL GROUP BY plan ORDER BY plan"
        )
        out["by_plan"] = [(r[0], int(r[1]), int(r[2])) for r in cur.fetchall()]

        cur.execute(
            "SELECT source, COUNT(DISTINCT user_id) FROM billing_grants "
            "WHERE revoked_at IS NULL AND starts_at <= %s AND ends_at > %s "
            "GROUP BY source ORDER BY source",
            (now, now),
        )
        out["active_by_source"] = [(r[0], int(r[1])) for r in cur.fetchall()]
        out["active_users"] = _scalar(
            cur,
            "SELECT COUNT(DISTINCT user_id) FROM billing_grants "
            "WHERE revoked_at IS NULL AND starts_at <= %s AND ends_at > %s",
            (now, now),
        )

        out["subs_renewing"] = _scalar(
            cur, "SELECT COUNT(*) FROM billing_subscriptions "
                 "WHERE state = 'active' AND expires_at > %s", (now - grace,))
        out["subs_failed"] = _scalar(
            cur, "SELECT COUNT(*) FROM billing_subscriptions "
                 "WHERE state = 'failed' AND expires_at > %s", (now - grace,))
        out["subs_canceled_live"] = _scalar(
            cur, "SELECT COUNT(*) FROM billing_subscriptions "
                 "WHERE state = 'canceled' AND expires_at > %s", (now,))
        # Churn: subscriptions whose paid period ended in the last 30 days
        # without a renewal, over those plus the ones still live.
        out["subs_ended_30d"] = _scalar(
            cur, "SELECT COUNT(*) FROM billing_subscriptions "
                 "WHERE state <> 'refunded' AND expires_at <= %s AND expires_at > %s",
            (now - grace, now - timedelta(days=30)))
        out["subs_canceled_30d"] = _scalar(
            cur, "SELECT COUNT(*) FROM billing_subscriptions "
                 "WHERE state = 'canceled' AND last_event_at > %s", (now - timedelta(days=30),))
        live = out["subs_renewing"] + out["subs_failed"] + out["subs_canceled_live"]
        denom = live + out["subs_ended_30d"]
        out["churn_30d"] = (out["subs_ended_30d"] / denom) if denom else None

        out["trials"] = _scalar(cur, "SELECT COUNT(*) FROM billing_grants WHERE source = 'trial'")
        out["trials_converted"] = _scalar(
            cur,
            "SELECT COUNT(DISTINCT g.user_id) FROM billing_grants g "
            "JOIN billing_payments p ON p.user_id = g.user_id AND p.created_at >= g.starts_at "
            "WHERE g.source = 'trial'",
        )
        out["terms_accepted"] = _scalar(cur, "SELECT COUNT(*) FROM billing_terms")

        cur.execute(
            "SELECT created_at, user_id, plan, total_amount, is_recurring, refunded_at, "
            "refund_source, telegram_payment_charge_id FROM billing_payments "
            "ORDER BY created_at DESC LIMIT 50"
        )
        out["recent"] = cur.fetchall()
        cur.execute(
            "SELECT id, created_at, user_id, kind, body FROM billing_support "
            "WHERE status = 'open' ORDER BY created_at DESC LIMIT 50"
        )
        out["support"] = cur.fetchall()
    conn.commit()
    return out


def reconcile(conn, limit: int = 100) -> dict:
    """Compare the last ``limit`` Stars transactions from Telegram with our
    payments: ids Telegram has that we never recorded, and refunds we missed."""
    resp = billing.tg_star_transactions(0, limit)
    if not resp.get("ok"):
        return {"ok": False, "error": str(resp.get("description") or "request failed")}
    txs = (resp.get("result") or {}).get("transactions") or []
    with conn.cursor() as cur:
        cur.execute("SELECT telegram_payment_charge_id, refunded_at FROM billing_payments")
        ours = {r[0]: r[1] for r in cur.fetchall()}
    conn.commit()
    missing, unrecorded_refunds = [], []
    for tx in txs:
        src = (tx.get("source") or {}).get("type")
        rcv = (tx.get("receiver") or {}).get("type")
        if src == "user" and tx.get("id") not in ours:
            missing.append(tx)
        elif rcv == "user" and tx.get("id") in ours and ours[tx.get("id")] is None:
            unrecorded_refunds.append(tx)
    return {"ok": True, "checked": len(txs), "missing": missing,
            "unrecorded_refunds": unrecorded_refunds}


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

def _e(v) -> str:
    return html.escape("" if v is None else str(v))


def _ts(v) -> str:
    return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, datetime) else _e(v)


def _refund_button(user_id, charge_id) -> str:
    return (f'<button data-act="refund" data-user="{_e(user_id)}" '
            f'data-charge="{_e(charge_id)}">Refund</button>')


def render(stats: dict, nonce: str, recon: dict | None = None) -> str:
    def rev(label):
        r = stats[f"rev_{label}"]
        return (f"<tr><td>{label}</td><td>{r['payments']}</td><td>{r['payers']}</td>"
                f"<td>{r['gross']} ⭐</td><td>{r['refunded']} ⭐</td><td><b>{r['net']} ⭐</b></td>"
                f"<td>${r['net'] * USD_PER_STAR:,.2f}</td></tr>")

    churn = stats["churn_30d"]
    conv = (stats["trials_converted"] / stats["trials"] * 100) if stats["trials"] else None
    rows_recent = "".join(
        f"<tr><td>{_ts(r[0])}</td><td>{_e(r[1])}</td><td>{_e(r[2])}</td><td>{_e(r[3])} ⭐</td>"
        f"<td>{'renewal' if r[4] else ''}</td>"
        f"<td>{(_ts(r[5]) + ' (' + _e(r[6]) + ')') if r[5] else ''}</td>"
        f"<td>{'' if r[5] else _refund_button(r[1], r[7])}</td></tr>"
        for r in stats["recent"]
    )
    rows_support = "".join(
        f"<tr><td>#{r[0]}</td><td>{_ts(r[1])}</td><td>{_e(r[2])}</td><td>{_e(r[3])}</td>"
        f"<td style='white-space:pre-wrap;max-width:420px'>{_e(r[4])}</td>"
        f"<td><textarea id=reply-{r[0]} rows=2 cols=30></textarea><br>"
        f"<button data-act=reply data-req={r[0]}>Reply</button> "
        f"<button data-act=close data-req={r[0]}>Close</button></td></tr>"
        for r in stats["support"]
    )
    recon_html = ""
    if recon is not None:
        if not recon.get("ok"):
            recon_html = f"<p>Reconcile failed: {_e(recon.get('error'))}</p>"
        else:
            items = "".join(
                f"<li>missing: {_e(t.get('id'))} — {_e(t.get('amount'))} ⭐, user "
                f"{_e(((t.get('source') or {}).get('user') or {}).get('id'))}</li>"
                for t in recon["missing"]
            ) + "".join(
                f"<li>refund not recorded: {_e(t.get('id'))} — {_e(t.get('amount'))} ⭐</li>"
                for t in recon["unrecorded_refunds"]
            )
            recon_html = (f"<p>Checked {recon['checked']} transactions.</p>"
                          f"<ul>{items or '<li>all match</li>'}</ul>")

    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>KusWise billing</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;color:#222}}table{{border-collapse:collapse;margin:8px 0 24px}}
td,th{{border:1px solid #ddd;padding:4px 8px;font-size:14px;text-align:left}}h2{{margin-top:28px}}</style></head><body>
<h1>⭐ Billing</h1>
<p>Prices: month {billing.PRICE_MONTH_STARS} ⭐ (subscription), year {billing.PRICE_YEAR_STARS} ⭐, half-price first month {billing.PRICE_HALF_STARS} ⭐ · trial {billing.TRIAL_DAYS} d · grace {billing.GRACE_HOURS} h. USD at ${USD_PER_STAR}/⭐ (payout available up to 21 days after payment).</p>
<h2>Revenue</h2>
<table><tr><th>period</th><th>payments</th><th>payers</th><th>gross</th><th>refunded</th><th>net</th><th>≈ USD</th></tr>
{rev('7d')}{rev('30d')}{rev('all')}</table>
<table><tr><th>plan</th><th>payments (not refunded)</th><th>stars</th></tr>
{''.join(f'<tr><td>{_e(p)}</td><td>{n}</td><td>{s} ⭐</td></tr>' for p, n, s in stats['by_plan'])}</table>
<h2>Premium now</h2>
<p>Active Premium users: <b>{stats['active_users']}</b> — {', '.join(f'{_e(s)}: {n}' for s, n in stats['active_by_source']) or 'none'}</p>
<p>Subscriptions: renewing {stats['subs_renewing']} · renewal failed {stats['subs_failed']} · canceled, still paid {stats['subs_canceled_live']}</p>
<p>Churn 30 d: {stats['subs_ended_30d']} ended without renewal, {stats['subs_canceled_30d']} canceled → {f'{churn * 100:.1f}%' if churn is not None else '—'}</p>
<p>Trials: {stats['trials']} · converted to paid: {stats['trials_converted']} ({f'{conv:.1f}%' if conv is not None else '—'}) · terms accepted: {stats['terms_accepted']}</p>
<h2>Support requests (open)</h2>
<table><tr><th>#</th><th>when</th><th>user</th><th>kind</th><th>text</th><th></th></tr>{rows_support or '<tr><td colspan=6>none</td></tr>'}</table>
<h2>Recent payments</h2>
<table><tr><th>when (UTC)</th><th>user</th><th>plan</th><th>stars</th><th></th><th>refunded</th><th></th></tr>{rows_recent or '<tr><td colspan=7>none</td></tr>'}</table>
<h2>Gift Premium</h2>
<p>user id <input id=gift-user size=14> days <input id=gift-days size=4 value=30> <button data-act=gift>Gift</button></p>
<p>Launch gift ({billing.LAUNCH_GIFT_DAYS} days to every onboarded user, once each): <button data-act=gift_launch data-dry=1>Count</button> <button data-act=gift_launch data-dry=0>Grant to all</button></p>
<h2>Reconcile with Telegram</h2>
<p><a href="?reconcile=1">Compare the last 100 Stars transactions</a></p>{recon_html}
<pre id=out></pre>
<script nonce="{nonce}">
document.addEventListener('click', async (ev) => {{
  const b = ev.target.closest('button[data-act]'); if (!b) return;
  const act = b.dataset.act; const body = {{action: act}};
  if (act === 'refund') {{ if (!confirm('Refund this payment through Telegram?')) return; body.user_id = b.dataset.user; body.charge_id = b.dataset.charge; }}
  if (act === 'gift') {{ body.user_id = document.getElementById('gift-user').value; body.days = document.getElementById('gift-days').value; }}
  if (act === 'gift_launch') {{ body.dry_run = b.dataset.dry === '1'; if (!body.dry_run && !confirm('Grant the launch gift to every onboarded user?')) return; }}
  if (act === 'reply') {{ body.request_id = b.dataset.req; body.text = document.getElementById('reply-' + b.dataset.req).value; }}
  if (act === 'close') {{ body.request_id = b.dataset.req; }}
  const r = await fetch(location.pathname, {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(body)}});
  document.getElementById('out').textContent = JSON.stringify(await r.json());
}});
</script></body></html>"""


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def run_action(conn, body: dict) -> tuple[int, dict]:
    action = body.get("action")
    if action == "refund":
        uid, charge = body.get("user_id"), body.get("charge_id")
        if not uid or not charge:
            return 400, {"ok": False, "error": "user_id and charge_id required"}
        res = billing.refund_payment(conn, int(uid), str(charge), source="admin")
        if res["ok"] and res["description"] != "already refunded":
            locale = i18n_mod.locale_of(get_profile(conn, int(uid)))
            text = i18n_mod.t("billing_d.paysupport_refunded", locale=locale, stars=res["stars"])
            if res.get("cancel_pending"):
                text += "\n\n" + i18n_mod.t("billing_d.check_renewal", locale=locale)
            send_message(int(uid), text)
        return (200 if res["ok"] else 502), res
    if action == "gift":
        try:
            uid, days = int(body.get("user_id")), int(body.get("days"))
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "user_id and days must be numbers"}
        if not 1 <= days <= 400:
            return 400, {"ok": False, "error": "days must be 1..400"}
        end = billing.grant_gift(conn, uid, days, note="admin gift")
        return 200, {"ok": True, "until": end.isoformat() if end else None}
    if action == "gift_launch":
        return 200, {"ok": True, **billing.gift_existing_users(conn, dry_run=bool(body.get("dry_run", True)))}
    if action in ("reply", "close"):
        try:
            req_id = int(body.get("request_id"))
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "request_id required"}
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM billing_support WHERE id = %s", (req_id,))
            row = cur.fetchone()
        if not row:
            return 404, {"ok": False, "error": "request not found"}
        uid = int(row[0])
        if action == "reply":
            text = (body.get("text") or "").strip()
            if not text:
                return 400, {"ok": False, "error": "empty reply"}
            profile = get_profile(conn, uid)
            resp = send_message(uid, i18n_mod.t("billing_d.support_reply",
                                                locale=i18n_mod.locale_of(profile),
                                                text=html.escape(text[:3500])))
            if not resp.get("ok"):
                return 502, {"ok": False, "error": str(resp.get("description") or "send failed")}
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE billing_support SET status = %s, answered_at = %s WHERE id = %s",
                ("answered" if action == "reply" else "closed", datetime.now(timezone.utc), req_id),
            )
        conn.commit()
        return 200, {"ok": True}
    return 400, {"ok": False, "error": "unknown action"}


class handler(BaseHTTPRequestHandler):
    def _headers(self, status: int, ctype: str, nonce: str | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for name, value in _STATIC_SECURITY_HEADERS:
            self.send_header(name, value)
        self.send_header("Content-Security-Policy", _csp(nonce or "none"))
        self.end_headers()

    def _unauthorized(self):
        self.send_response(401)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("WWW-Authenticate", 'Basic realm="KusWise Billing", charset="UTF-8"')
        for name, value in _STATIC_SECURITY_HEADERS:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(b"Unauthorized")

    def _json(self, status: int, data: dict):
        self._headers(status, "application/json")
        self.wfile.write(json.dumps(data, default=str).encode("utf-8"))

    @http_handler("admin_billing")
    def do_GET(self):
        if not _authorized(self.headers):
            self._unauthorized()
            return
        query = parse_qs(urlsplit(self.path).query)
        nonce = secrets.token_urlsafe(16)
        conn = get_conn()
        try:
            init_db(conn)
            stats = collect_stats(conn)
            recon = reconcile(conn) if query.get("reconcile") == ["1"] else None
            body = render(stats, nonce, recon)
        except Exception as exc:
            error("admin_billing_render_failed", exc=exc)
            body = "<pre>Error rendering billing page (see logs)</pre>"
        finally:
            try:
                conn.close()
            except Exception:
                pass
        self._headers(200, "text/html; charset=utf-8", nonce)
        self.wfile.write(body.encode("utf-8"))

    @http_handler("admin_billing")
    def do_POST(self):
        if not _authorized(self.headers):
            self._unauthorized()
            return
        if not _same_origin(self.headers):
            self._json(403, {"ok": False, "error": "origin mismatch"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length > 16 * 1024:
            self._json(413, {"ok": False, "error": "payload too large"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception:
            self._json(400, {"ok": False, "error": "bad json"})
            return
        conn = get_conn()
        try:
            init_db(conn)
            status, data = run_action(conn, body if isinstance(body, dict) else {})
        except Exception as exc:
            error("admin_billing_action_failed", exc=exc)
            status, data = 500, {"ok": False, "error": "internal"}
        finally:
            try:
                conn.close()
            except Exception:
                pass
        self._json(status, data)
