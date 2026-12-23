"""A text PDF of the same authorised snapshot as the shared page, without remote photos."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate

from lib import patterns, reports
from lib.telegram_helpers import html_to_plain

_FONTS = Path(__file__).resolve().parents[1] / "assets" / "fonts"
for _weight in ("Regular", "Bold"):
    pdfmetrics.registerFont(TTFont(_weight, str(_FONTS / f"NotoSans-{_weight}.ttf")))


def _page(canvas, doc):
    canvas.setFont("Bold", 10)
    canvas.setFillColor(HexColor("#805B22"))
    canvas.drawString(44, A4[1] - 38, "kuswise.")
    canvas.drawRightString(A4[0] - 44, 30, str(doc.page))
    canvas.setStrokeColor(HexColor("#D6C5A7"))
    canvas.line(44, A4[1] - 46, A4[0] - 44, A4[1] - 46)


def render_pdf(report: dict) -> bytes:
    loc = report["locale"]

    def t(key, **kw):
        return reports._t(key, loc, **kw)

    def date(d):
        return reports._date_plain(d, loc)

    def nutrients(row):
        return (f"{round(row['kcal'])} {t('unit_kcal')}  ·  "
                + t("report_macros", p=round(row["protein"]), c=round(row["carbs"]), f=round(row["fat"])))

    def style(name, size, font="Regular", color="#332B21", before=0, keep=False):
        return ParagraphStyle(name, fontName=font, fontSize=size, leading=size * 1.45,
                              textColor=HexColor(color), spaceBefore=before, spaceAfter=4,
                              keepWithNext=keep, splitLongWords=True)

    title = style("title", 20, "Bold", keep=True)
    heading = style("heading", 14, "Bold", "#9C460A", 12, True)
    day_title = style("date", 12, "Bold", before=9, keep=True)
    normal = style("body", 10)
    muted = style("detail", 9, color="#776348")
    total = style("total", 10, "Bold", "#805B22", 3)
    story = []

    def line(value, fmt=normal):
        # Paragraph supports markup. Diary text must always remain literal.
        story.append(Paragraph(escape(str(value)), fmt))

    doctor = report["kind"] == reports.KIND_DOCTOR
    name = t("report_title_doctor" if doctor else "report_title_coach")
    line(name, title)
    line(t("report_period", date_from=date(report["date_from"]), date_to=date(report["date_to"])))
    line(t("report_summary"), heading)
    line(f"{t('report_days_logged')}: {report['days_logged']}")
    avg = report.get("avg")
    if avg:
        line(f"{t('report_avg_day')}: {nutrients(avg)}  ·  {t('report_fiber', g=avg['fiber'])}")
    weights = report.get("weights")
    if weights:
        values = weights[:1] + weights[-1:] if len(weights) > 1 else weights
        line(f"{t('report_weight')}: " + " – ".join(str(w["kg"]) for w in values) + " " + t("unit_kg"))

    if doctor and not report.get("consent"):
        line(t("report_no_consent"), muted)
    elif doctor:
        health = report.get("health") or {}
        from lib.health import custom_of
        health = dict(health, allergens=[*(health.get("allergens") or []), *custom_of(health)])
        if health.get("allergens") or health.get("conditions"):
            line(t("report_health"), heading)
            for key in ("allergens", "conditions"):
                if health.get(key):
                    line(t("report_" + key) + ": " + ", ".join(map(str, health[key])))
        line(t("report_wellbeing"), heading)
        notes = report.get("wellbeing") or []
        if not notes:
            line(t("report_wellbeing_empty"))
        for n in sorted(notes, key=lambda x: (str(x.get("date")), str(x.get("time") or ""))):
            label = patterns.symptom_label(n["symptom"], loc) if n.get("symptom") else ""
            text = str(n.get("text") or "")
            what = ": ".join(filter(None, [label, text if text != label else ""]))
            if n.get("severity") in (1, 2, 3):
                what += f" ({t('report_severity', n=n['severity'])})"
            line(f"{date(n.get('date'))}  {n.get('time') or ''}  ·  {what}")
        analysis = report.get("patterns")
        if analysis and analysis.status == patterns.STATUS_OK and analysis.patterns:
            line(t("report_patterns"), heading)
            for pattern in analysis.patterns:
                line(html_to_plain(patterns.pattern_line(pattern, loc)))
            line(patterns.footer(loc), muted)
        if report.get("questions"):
            line(t("report_questions"), heading)
            for i, question in enumerate(report["questions"], 1):
                line(f"{i}. {question}")

    line(t("report_diary"), heading)
    if not report["days"]:
        line(t("report_empty"))
    for day in report["days"]:
        line(date(day["date"]), day_title)
        for meal in day["meals"]:
            line(f"{meal['time']}   {meal['dish']}   ·   {nutrients(meal)}")
        water = f"  ·  {int(day['water'])} {t('unit_ml')}" if day.get("water") else ""
        line(f"{t('report_day_total')}   {nutrients(day)}{water}", total)
    line(t("report_not_medical"), muted)
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=38, rightMargin=38, topMargin=54,
                            bottomMargin=46, title=name, author="KusWise")
    doc.build(story, onFirstPage=_page, onLaterPages=_page)
    return output.getvalue()
