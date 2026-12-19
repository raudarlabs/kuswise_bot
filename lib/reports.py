"""Stream I: reports for a trainer or a doctor by link (RELEASE_2_0_PLAN N7, 4.3).

``/report`` makes a read-only link to a web page (``api/report.py``) with
the diary for a period: meals by day with time, kcal and macros, water,
weight. The "to the doctor" variant adds the wellbeing timeline, the
allergens and conditions from ``/health``, the "food -> wellbeing"
patterns (only when they pass the thresholds) and 3-5 questions worth
asking the doctor. It needs health consent — checked when the link is made
*and* every time it is opened, so withdrawing consent hides it at once.

Security:

* The token is 256 random bits (``secrets.token_urlsafe(32)``). Only its
  SHA-256 is stored; the plain token exists only in the message to the user.
* A link resolves to exactly one ``report_links`` row; every query of the
  page takes ``user_id`` from that row, never from the request.
* A link works for ``LINK_TTL_DAYS`` and stops at once when revoked.
  ``/delete`` removes the rows (``lib.privacy.USER_TABLES``).
* The page is ``noindex``, ``no-store`` and ``no-referrer``.

Tariff (plan §3): the free tier gets the last 7 days by link; Premium (or
anyone while billing is off) chooses the period and gets dish photos.
The PDF is a separate download, authorised on each request.
"""
from __future__ import annotations

import hashlib
import html
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from lib import i18n as i18n_mod
from lib.log import error

KIND_COACH = "coach"
KIND_DOCTOR = "doctor"
KINDS = (KIND_COACH, KIND_DOCTOR)

LINK_TTL_DAYS = 7
MAX_ACTIVE_LINKS = 10
FREE_PERIOD_DAYS = 7
PERIODS = (7, 14, 28, 90)          # Premium choices
DOCTOR_DEFAULT_DAYS = 28
MAX_MEALS_IN_REPORT = 1500

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")

BOT_URL = "https://t.me/kuswise_bot"


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(f"insights_i.{key}", locale=locale, **kw)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Tokens and links
# ---------------------------------------------------------------------------

def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_token_format(token: str | None) -> bool:
    return bool(token and _TOKEN_RE.match(token))


def allowed_periods(full: bool) -> tuple[int, ...]:
    return PERIODS if full else (FREE_PERIOD_DAYS,)


def report_url(token: str) -> str:
    """Only send tokens to the domain attached to this environment."""
    if os.environ.get("VERCEL_ENV") == "preview" and os.environ.get("VERCEL_GIT_COMMIT_REF") == "staging":
        return f"https://reports.kuswise.com/api/report?t={token}"
    from lib.telegram_helpers import _resolve_host  # shared VERCEL_URL check
    host = _resolve_host() or "invalid.invalid"
    return f"https://{host}/api/report?t={token}"


def count_active(conn, user_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT COUNT(*) FROM report_links
               WHERE user_id = %s AND revoked_at IS NULL AND expires_at > NOW()""",
            (user_id,),
        )
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def create_link(conn, user_id: int, kind: str, days: int, today: date, *,
                full: bool, consent: bool) -> tuple[str, str | None, dict | None]:
    """Make a link. Returns ``(status, token, link)``; status is ``ok`` |
    ``bad_kind`` | ``bad_period`` | ``no_consent`` | ``too_many``."""
    if kind not in KINDS:
        return "bad_kind", None, None
    if days not in allowed_periods(full):
        return "bad_period", None, None
    if kind == KIND_DOCTOR and not consent:
        return "no_consent", None, None
    if count_active(conn, user_id) >= MAX_ACTIVE_LINKS:
        return "too_many", None, None
    token = new_token()
    d_from = (today - timedelta(days=days - 1)).isoformat()
    expires = _now() + timedelta(days=LINK_TTL_DAYS)
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO report_links (user_id, token_hash, kind, date_from, date_to, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (user_id, hash_token(token), kind, d_from, today.isoformat(), expires),
        )
        row = cur.fetchone()
    conn.commit()
    link = {"id": row[0] if row else None, "user_id": user_id, "kind": kind,
            "date_from": d_from, "date_to": today.isoformat(), "expires_at": expires}
    return "ok", token, link


def list_links(conn, user_id: int) -> list[dict]:
    """Active (not revoked, not expired) links of the user, newest first."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, kind, date_from, date_to, expires_at, views FROM report_links
               WHERE user_id = %s AND revoked_at IS NULL AND expires_at > NOW()
               ORDER BY created_at DESC LIMIT %s""",
            (user_id, MAX_ACTIVE_LINKS),
        )
        rows = cur.fetchall() or []
    return [{"id": r[0], "kind": r[1], "date_from": r[2], "date_to": r[3],
             "expires_at": r[4], "views": r[5]} for r in rows]


def revoke_link(conn, user_id: int, link_id: int) -> bool:
    """Revoke one of the user's own links. Another user's id does nothing."""
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE report_links SET revoked_at = NOW()
               WHERE id = %s AND user_id = %s AND revoked_at IS NULL""",
            (int(link_id), user_id),
        )
        n = cur.rowcount or 0
    conn.commit()
    return n > 0


def resolve(conn, token: str | None) -> dict | None:
    """The link a token opens, or None (bad format, unknown, revoked,
    expired). Counts the view."""
    if not valid_token_format(token):
        return None
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, user_id, kind, date_from, date_to, expires_at, revoked_at
               FROM report_links WHERE token_hash = %s""",
            (hash_token(token),),
        )
        row = cur.fetchone()
    if not row:
        return None
    link = {"id": row[0], "user_id": row[1], "kind": row[2], "date_from": row[3],
            "date_to": row[4], "expires_at": _aware(row[5]), "revoked_at": row[6]}
    if link["revoked_at"] is not None:
        return None
    if link["expires_at"] is None or link["expires_at"] <= _now():
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE report_links SET views = views + 1 WHERE id = %s", (link["id"],))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    return link


# ---------------------------------------------------------------------------
# Report data
# ---------------------------------------------------------------------------

def _local_hhmm(meal: dict, tz) -> str:
    from lib.summary import meal_time
    t = meal_time(meal)
    if t is None:
        return ""
    try:
        return t.astimezone(tz).strftime("%H:%M")
    except Exception:
        return t.strftime("%H:%M")


def build_report(conn, link: dict) -> dict:
    """Everything the page shows, read for ``link["user_id"]`` only."""
    from lib import summary
    from lib.database import get_profile
    from lib.datehelpers import user_tz
    from lib.privacy import has_health_consent

    user_id = int(link["user_id"])
    profile = get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    tz = user_tz(profile)
    d_from, d_to = link["date_from"], link["date_to"]
    full = summary.full_access(conn, user_id)

    meals = summary.load_meals(conn, user_id, d_from, d_to)[:MAX_MEALS_IN_REPORT]
    try:
        water = summary.water_by_day(conn, user_id, d_from, d_to)
    except Exception:
        water = {}
        try:
            conn.rollback()
        except Exception:
            pass
    try:
        weights = summary.weights_between(conn, user_id, d_from, d_to)
    except Exception:
        weights = []
        try:
            conn.rollback()
        except Exception:
            pass

    days: dict[str, dict] = {}
    for m in meals:
        day = days.setdefault(m["date"], {"date": m["date"], "meals": [],
                                          "kcal": 0.0, "protein": 0.0, "carbs": 0.0,
                                          "fat": 0.0, "fiber": 0.0})
        day["meals"].append({
            "id": m["id"], "time": _local_hhmm(m, tz), "type": m.get("meal_type") or "",
            "dish": m.get("description") or "", "kcal": round(float(m["calories"] or 0)),
            "protein": round(float(m["protein_g"] or 0)), "carbs": round(float(m["carbs_g"] or 0)),
            "fat": round(float(m["fat_g"] or 0)), "fiber": round(float(m["fiber_g"] or 0)),
            "photo": bool(full and m.get("photo_file_id")),
        })
        for k, src in (("kcal", "calories"), ("protein", "protein_g"), ("carbs", "carbs_g"),
                       ("fat", "fat_g"), ("fiber", "fiber_g")):
            day[k] += float(m[src] or 0)
    for d, ml in water.items():
        if d in days:
            days[d]["water"] = ml
    n = len(days)
    avg = {k: round(sum(v[k] for v in days.values()) / n) for k in
           ("kcal", "protein", "carbs", "fat", "fiber")} if n else {}

    report = {
        "kind": link["kind"], "locale": locale, "date_from": d_from, "date_to": d_to,
        "expires_at": link.get("expires_at"), "days": [days[k] for k in sorted(days)],
        "days_logged": n, "avg": avg, "weights": weights, "photos": full,
        "wellbeing": None, "health": None, "patterns": None, "questions": [],
    }

    if link["kind"] == KIND_DOCTOR:
        consent = False
        try:
            consent = has_health_consent(conn, user_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
        report["consent"] = consent
        if consent:
            _add_health(conn, user_id, profile, report, locale)
    return report


def _add_health(conn, user_id: int, profile: dict, report: dict, locale: str) -> None:
    from lib import patterns
    from lib.database import get_health_profile
    try:
        report["health"] = get_health_profile(conn, user_id)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    reader = patterns.wellbeing_reader()
    notes: list[dict] = []
    if reader is not None:
        try:
            notes = list(reader(conn, user_id, date.fromisoformat(report["date_from"]),
                                date.fromisoformat(report["date_to"])) or [])
        except Exception as exc:
            error("report_wellbeing_failed", exc=exc, user_id=user_id)
            try:
                conn.rollback()
            except Exception:
                pass
    report["wellbeing"] = notes
    analysis = None
    try:
        analysis = patterns.find_patterns(conn, user_id, profile,
                                          date.fromisoformat(report["date_to"]))
        report["patterns"] = analysis
    except Exception as exc:
        error("report_patterns_failed", exc=exc, user_id=user_id)
    symptoms: list[str] = []
    for n in notes:
        if patterns.is_bad_note(n):
            label = (patterns.symptom_label(n["symptom"], locale) if n.get("symptom")
                     else str(n.get("text") or "")[:40])
            if label and label not in symptoms:
                symptoms.append(label)
    report["questions"] = patterns.doctor_questions(
        analysis or patterns.Analysis(patterns.STATUS_NEED_DATA), symptoms, locale)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

def _e(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _date_plain(d, locale: str) -> str:
    from lib.datehelpers import format_date_long
    try:
        dt = date.fromisoformat(str(d)[:10])
    except ValueError:
        return str(d)
    return f"{format_date_long(datetime(dt.year, dt.month, dt.day), locale)} {dt.year}"


def _date_label(d, locale: str) -> str:
    return _e(_date_plain(d, locale))


_CSS = """
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{line-height:1.45;overflow-wrap:anywhere;font-family:-apple-system,Segoe UI,Roboto,Noto Sans,sans-serif;margin:0;background:#F6F0E5;color:#332B21}
main{max-width:820px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:26px;margin:0 0 4px;font-family:Literata,Georgia,serif;font-style:italic;font-weight:500}h2{font-size:18px;margin:28px 0 8px}
.muted{color:#776348;font-size:14px}.card{background:#FFFAF0;border:1px solid #D6C5A7;border-radius:17px;padding:14px 16px;margin:10px 0}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:left;padding:6px 4px;border-bottom:1px solid #E7DAC2;
vertical-align:top}th{color:#9C460A;font-weight:600}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.tot td{font-weight:600;border-bottom:none}img.ph{width:64px;max-width:100%;height:64px;object-fit:cover;border-radius:8px}
.note{background:#F8DDB9;border-radius:8px;padding:10px 12px;font-size:14px}
.btn{display:inline-block;background:#805B22;color:#FFF6E5;border:0;border-radius:999px;padding:11px 18px;font-size:15px;font-weight:600;
text-decoration:none;cursor:pointer}footer{margin-top:36px;font-size:14px;color:#776348}
table:not(.diary) td:first-child{width:34%;color:#776348}
.diary td:first-child,.diary th:first-child{width:4em}
.diary .n{width:6em}
@media screen and (max-width:600px){
 main{padding:20px 14px 36px}.card{padding:10px 14px}h1{font-size:24px}h2{margin-top:20px}
 table,tbody{display:block}tr{display:grid;gap:3px;border-bottom:1px solid #E7DAC2;padding:10px 0}
 tr:last-child{border:0}td,th{padding:0;border:0}td.n{text-align:left}
 table:not(.diary) td:first-child{width:auto;font-size:13px;text-align:left}
 .diary tr{grid-template-columns:3.5em minmax(0,1fr);gap:5px 8px}
 .diary tr:first-child{display:none}.diary td:first-child,.diary td.n{width:auto}
 .diary td:first-child{color:#776348}.diary td:nth-child(2){font-size:15px}
 .diary td.n{grid-column:2;font-size:13px;color:#805B22}
 .diary td.n::before{content:attr(data-label) " · ";font-weight:600}
 .diary .tot td:nth-child(2),.diary .tot td.n{grid-column:1/-1}
 .diary .tot td:first-child{display:none}
}
@media print{body{background:#fff}.noprint{display:none}.card{box-shadow:none;border:1px solid #ddd;break-inside:avoid}}
"""


def render_html(report: dict, token: str, nonce: str) -> str:
    """The report page. Every value from the diary is escaped."""
    loc = report["locale"]
    title = _t("report_title_doctor" if report["kind"] == KIND_DOCTOR else "report_title_coach", loc)
    out: list[str] = [
        "<!doctype html><html lang=\"", _e(loc), "\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        "<meta name=\"robots\" content=\"noindex,nofollow\">",
        f"<title>{_e(title)} — KusWise</title><style nonce=\"{_e(nonce)}\">{_CSS}</style></head><body><main>",
        f"<h1>{_e(title)}</h1>",
        "<p class=\"muted\">",
        _e(_t("report_period", loc, date_from=_date_plain(report["date_from"], loc),
              date_to=_date_plain(report["date_to"], loc))),
        "</p>",
    ]
    exp = report.get("expires_at")
    if isinstance(exp, datetime):
        out += ["<p class=\"muted\">",
                _e(_t("report_expires", loc, date=_date_plain(exp.date().isoformat(), loc))), "</p>"]
    out.append(f'<p class="noprint"><a class="btn" id="pdf" download '
               f'href="/api/report?t={_e(token)}&amp;format=pdf">{_e(_t("report_save_pdf", loc))}</a></p>')

    # Summary
    avg = report.get("avg") or {}
    out.append(f"<h2>{_e(_t('report_summary', loc))}</h2><div class=\"card\"><table>")
    out.append(f"<tr><td>{_e(_t('report_days_logged', loc))}</td>"
               f"<td class=\"n\">{report['days_logged']}</td></tr>")
    if avg:
        out.append(f"<tr><td>{_e(_t('report_avg_day', loc))}</td><td class=\"n\">"
                   f"{avg['kcal']} {_e(_t('unit_kcal', loc))} · "
                   f"{_e(_t('report_macros', loc, p=avg['protein'], c=avg['carbs'], f=avg['fat']))} · "
                   f"{_e(_t('report_fiber', loc, g=avg['fiber']))}</td></tr>")
    weights = report.get("weights") or []
    if weights:
        w = " → ".join(f"{_e(x['kg'])}" for x in (weights[:1] + weights[-1:] if len(weights) > 1 else weights))
        out.append(f"<tr><td>{_e(_t('report_weight', loc))}</td><td class=\"n\">{w} "
                   f"{_e(_t('unit_kg', loc))}</td></tr>")
    out.append("</table></div>")

    if report["kind"] == KIND_DOCTOR:
        out += _doctor_sections(report, loc)

    # Diary by day
    out.append(f"<h2>{_e(_t('report_diary', loc))}</h2>")
    if not report["days"]:
        out.append(f"<div class=\"card muted\">{_e(_t('report_empty', loc))}</div>")
    for day in report["days"]:
        out.append(f"<div class=\"card\"><b>{_date_label(day['date'], loc)}</b><table class=\"diary\">")
        out.append(f"<tr><th>{_e(_t('report_col_time', loc))}</th><th>{_e(_t('report_col_dish', loc))}</th>"
                   f"<th class=\"n\">{_e(_t('unit_kcal', loc))}</th>"
                   f"<th class=\"n\">{_e(_t('report_col_pcf', loc))}</th></tr>")
        for m in day["meals"]:
            photo = ""
            if m.get("photo") and report.get("photos"):
                photo = (f"<br><img class=\"ph\" loading=\"lazy\" alt=\"\" "
                         f"src=\"/api/report?t={_e(token)}&amp;photo={int(m['id'])}\">")
            out.append(f"<tr><td>{_e(m['time'])}</td><td>{_e(m['dish'])}{photo}</td>"
                       f"<td class=\"n\" data-label=\"{_e(_t('unit_kcal', loc))}\">{m['kcal']}</td>"
                       f"<td class=\"n\" data-label=\"{_e(_t('report_col_pcf', loc))}\">{m['protein']}/{m['carbs']}/{m['fat']}</td></tr>")
        water = day.get("water")
        water_txt = f" · 💧 {int(water)} {_e(_t('unit_ml', loc))}" if water else ""
        out.append(f"<tr class=\"tot\"><td></td><td>{_e(_t('report_day_total', loc))}{water_txt}</td>"
                   f"<td class=\"n\" data-label=\"{_e(_t('unit_kcal', loc))}\">{round(day['kcal'])}</td>"
                   f"<td class=\"n\" data-label=\"{_e(_t('report_col_pcf', loc))}\">{round(day['protein'])}/{round(day['carbs'])}/{round(day['fat'])}</td></tr>")
        out.append("</table></div>")

    out += [
        "<footer>", _e(_t("report_footer", loc)), " <a href=\"", BOT_URL, "\">@kuswise_bot</a><br>",
        _e(_t("report_not_medical", loc)), "</footer></main>",
        "</body></html>",
    ]
    return "".join(out)


def _doctor_sections(report: dict, loc: str) -> list[str]:
    from lib import patterns
    out: list[str] = []
    if not report.get("consent"):
        out.append(f"<div class=\"note\">{_e(_t('report_no_consent', loc))}</div>")
        return out
    health = report.get("health") or {}
    if health.get("allergens") or health.get("conditions"):
        out.append(f"<h2>{_e(_t('report_health', loc))}</h2><div class=\"card\"><table>")
        if health.get("allergens"):
            out.append(f"<tr><td>{_e(_t('report_allergens', loc))}</td>"
                       f"<td>{_e(', '.join(map(str, health['allergens'])))}</td></tr>")
        if health.get("conditions"):
            out.append(f"<tr><td>{_e(_t('report_conditions', loc))}</td>"
                       f"<td>{_e(', '.join(map(str, health['conditions'])))}</td></tr>")
        out.append("</table></div>")

    out.append(f"<h2>{_e(_t('report_wellbeing', loc))}</h2>")
    notes = report.get("wellbeing") or []
    if not notes:
        out.append(f"<div class=\"card muted\">{_e(_t('report_wellbeing_empty', loc))}</div>")
    else:
        out.append("<div class=\"card\"><table>")
        for n in sorted(notes, key=lambda x: (str(x.get("date")), str(x.get("time") or ""))):
            label = (patterns.symptom_label(n["symptom"], loc) if n.get("symptom") else "")
            text = str(n.get("text") or "")
            what = label if not text or text == label else (f"{label}: {text}" if label else text)
            sev = n.get("severity")
            sev_txt = f" ({_e(_t('report_severity', loc, n=sev))})" if sev in (1, 2, 3) else ""
            out.append(f"<tr><td class=\"n\">{_date_label(n.get('date'), loc)} {_e(n.get('time') or '')}"
                       f"</td><td>{_e(what)}{sev_txt}</td></tr>")
        out.append("</table></div>")

    analysis = report.get("patterns")
    if analysis is not None and analysis.status == patterns.STATUS_OK and analysis.patterns:
        out.append(f"<h2>{_e(_t('report_patterns', loc))}</h2><div class=\"card\">")
        for p in analysis.patterns:
            # pattern_line is Telegram HTML (escaped values, <b> tags only)
            out.append(f"<p>{patterns.pattern_line(p, loc)}</p>")
        out.append(f"<p class=\"muted\"><i>{_e(patterns.footer(loc))}</i></p></div>")
    if report.get("questions"):
        out.append(f"<h2>{_e(_t('report_questions', loc))}</h2><div class=\"card\"><ol>")
        out += [f"<li>{_e(q)}</li>" for q in report["questions"]]
        out.append("</ol></div>")
    return out


def not_found_html(locale: str = "uk") -> str:
    return ("<!doctype html><html><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"robots\" content=\"noindex,nofollow\"><title>KusWise</title>"
            f"<style>{_CSS}</style></head><body><main><h1>{_e(_t('report_gone_title', locale))}</h1>"
            f"<p>{_e(_t('report_gone', locale))}</p>"
            f"<p><a class=\"btn\" href=\"{BOT_URL}\">@kuswise_bot</a></p></main></body></html>")


def photo_file_id(conn, link: dict, meal_id: int) -> str | None:
    """The photo of one meal inside the link's period and owner, if any."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT photo_file_id FROM meals
               WHERE id = %s AND user_id = %s AND date >= %s AND date <= %s""",
            (int(meal_id), int(link["user_id"]), link["date_from"], link["date_to"]),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] else None
