"""Shareable weekly recap PNG cards (F-12).

Two layers:

1. ``compute_weekly_stats(...)`` — pure aggregation over recent meals,
   weight history, and the streak row. Pure dict-in / dict-out, easy to test.
2. ``render_recap_png(stats)``    — Pillow-rendered 1080×1350 (Instagram
   Story) PNG. Returns raw PNG bytes ready for Telegram ``sendPhoto``.

The renderer doesn't ship a TTF — it falls back to ``ImageFont.load_default
(size=N)`` (Pillow 10.1+) when no system font is available. The result is
a clean monospaced look on Vercel's runtime; we can layer in a custom
font later without changing callers.
"""
from __future__ import annotations

import io
import os
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Optional

import qrcode
from qrcode.constants import ERROR_CORRECT_M
from PIL import Image, ImageDraw, ImageFont


# Bot URL embedded in the recap card's QR code.
_BOT_URL = "https://t.me/kuswise_bot"
# QR target size on the canvas (square). Width includes a few px of white
# padding so the code scans cleanly against the dark background.
_QR_PX = 280


# Bundled font (Apache-2.0, ships in the repo at assets/fonts/). Noto Sans
# has full Cyrillic coverage so UA section labels actually
# render glyphs instead of tofu boxes on Vercel's bare runtime.
_FONT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "assets", "fonts",
)
_BUNDLED_BOLD    = os.path.join(_FONT_DIR, "NotoSans-Bold.ttf")
_BUNDLED_REGULAR = os.path.join(_FONT_DIR, "NotoSans-Regular.ttf")
# KusWise 2.0 brand face (same as the Mini App and the iPhone app); Noto
# stays as the fallback. Both cover Latin and Cyrillic.
_BRAND_BOLD      = os.path.join(_FONT_DIR, "GolosText-ExtraBold.ttf")
_BRAND_REGULAR   = os.path.join(_FONT_DIR, "GolosText-Regular.ttf")
# The cat Kus on his dark disc, pasted in a corner of the share images.
_KUS_BADGE       = os.path.join(os.path.dirname(_FONT_DIR), "kus-badge.png")


# Canvas — Instagram Story format (9:16, fits Telegram preview without crop).
W, H = 1080, 1350

# Theme — KusWise 2.0 "Poster" palette: warm ginger glow at the top fading
# into graphite, cream text, the cat's ginger fur as the accent.
_BG_TOP    = (74, 46, 20)      # #4A2E14
_BG_BOTTOM = (17, 18, 20)      # #111214
_FG        = (243, 237, 223)   # #F3EDDF
_DIM       = (184, 177, 164)   # #B8B1A4
_ACCENT    = (249, 150, 30)    # #F9961E
_GOLD      = (216, 183, 123)   # #D8B77B


def paste_kus_badge(img: Image.Image, size: int, x: int, y: int) -> None:
    """Paste the cat logo at (x, y); silently skipped if the file is missing."""
    try:
        badge = Image.open(_KUS_BADGE).convert("RGBA").resize((size, size), Image.LANCZOS)
        # The logo file has square black corners: cut it to a circle.
        mask = Image.new("L", (size * 4, size * 4), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, size * 4 - 1, size * 4 - 1], fill=255)
        mask = mask.resize((size, size), Image.LANCZOS)
        img.paste(badge, (x, y), mask)
    except Exception:
        pass


def _make_qr_image(url: str, target_px: int = _QR_PX) -> Image.Image:
    """Render a QR code as a square PIL Image with white padding so it
    scans reliably against the dark recap canvas.

    ERROR_CORRECT_M (~15% damage tolerance) is enough headroom for the
    PNG to survive Telegram's image re-compression on share.
    """
    qr = qrcode.QRCode(
        version=None,                 # auto-pick the smallest version that fits
        error_correction=ERROR_CORRECT_M,
        box_size=10,                  # final size scaled by .resize() below
        border=2,                     # white quiet zone, in modules
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    # Square resize. NEAREST keeps the modules crisp (no anti-alias smearing).
    return img.resize((target_px, target_px), Image.NEAREST)


def _try_truetype(size: int, *, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Return a font of the requested pixel size with Cyrillic coverage.

    Tries: bundled Noto Sans (always present in the repo) → common system
    fonts → Pillow's scaled default. The bundled Noto path is the only
    one that's reliable on Vercel's runtime, so it goes first.
    """
    candidates = [
        _BRAND_BOLD if bold else _BRAND_REGULAR,
        _BUNDLED_BOLD if bold else _BUNDLED_REGULAR,
        # Defensive fallbacks — almost certainly absent on Vercel but free.
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        # macOS dev box:
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def compute_weekly_stats(
    meals_last_7d: list[dict],
    weight_history_recent: list[dict],
    streak_row: Optional[dict],
    end_date: Optional[date] = None,
) -> dict:
    """Aggregate one user's last-7-days into a render-ready dict.

    Inputs are intentionally already-fetched lists (no DB conn) so this
    function is trivially testable.

    ``meals_last_7d`` items expect at least: ``date`` (YYYY-MM-DD),
    ``description``, ``calories`` (float). Extra fields are ignored.

    ``weight_history_recent`` items expect: ``weight_kg`` (float),
    ``recorded_at`` (datetime or YYYY-MM-DD string). Newest-first or
    oldest-first — both work, we sort.

    Returns:
        {
          "end_date":      "2026-04-25",
          "days_logged":   5,
          "avg_kcal":      1820,
          "streak":        12,
          "top_food":      "Chicken with rice",
          "top_food_count": 4,
          "weight_delta":  -0.6,    # kg, None if < 2 weight points
        }
    """
    if end_date is None:
        end_date = date.today()
    start_date = end_date - timedelta(days=6)

    # --- Days logged, average kcal, and macro totals (for distribution) ---
    days_with_meals: set[str] = set()
    cal_per_day: dict[str, float] = {}
    total_protein_g = 0.0
    total_carbs_g   = 0.0
    total_fat_g     = 0.0
    for m in meals_last_7d or []:
        d = (m.get("date") or "")[:10]
        if not d:
            continue
        # Stay within the 7-day window even if the caller over-fetched.
        try:
            d_obj = date.fromisoformat(d)
        except ValueError:
            continue
        if d_obj < start_date or d_obj > end_date:
            continue
        days_with_meals.add(d)
        cal_per_day[d] = cal_per_day.get(d, 0.0) + float(m.get("calories") or 0)
        try:
            total_protein_g += float(m.get("protein_g") or 0)
            total_carbs_g   += float(m.get("carbs_g")   or 0)
            total_fat_g     += float(m.get("fat_g")     or 0)
        except (TypeError, ValueError):
            continue

    days_logged = len(days_with_meals)
    avg_kcal = round(sum(cal_per_day.values()) / days_logged) if days_logged else 0

    # --- Macro distribution as % of total kcal (4/4/9) ---
    p_kcal = total_protein_g * 4
    c_kcal = total_carbs_g   * 4
    f_kcal = total_fat_g     * 9
    macro_kcal = p_kcal + c_kcal + f_kcal
    if macro_kcal > 0:
        protein_pct = round(p_kcal / macro_kcal * 100)
        carbs_pct   = round(c_kcal / macro_kcal * 100)
        # Force the three values to sum to exactly 100 (round-trip safety).
        fat_pct = 100 - protein_pct - carbs_pct
    else:
        protein_pct = carbs_pct = fat_pct = None

    # --- Weight delta over the window (newest in window − oldest in window) ---
    def _as_date(row) -> Optional[date]:
        ts = row.get("recorded_at") or row.get("created_at")
        if ts is None:
            return None
        if hasattr(ts, "date"):
            try: return ts.date()
            except Exception: return None
        if isinstance(ts, date):
            return ts
        if isinstance(ts, str):
            try: return date.fromisoformat(ts[:10])
            except ValueError: return None
        return None

    in_window = []
    for r in weight_history_recent or []:
        d = _as_date(r)
        if d is None:
            continue
        if d < start_date or d > end_date:
            continue
        if r.get("weight_kg") is None:
            continue
        in_window.append((d, float(r["weight_kg"])))
    weight_delta: Optional[float] = None
    if len(in_window) >= 2:
        in_window.sort(key=lambda t: t[0])
        weight_delta = round(in_window[-1][1] - in_window[0][1], 2)

    return {
        "end_date":       end_date.isoformat(),
        "days_logged":    days_logged,
        "avg_kcal":       int(avg_kcal),
        "streak":         int((streak_row or {}).get("current_streak") or 0),
        "weight_delta":   weight_delta,
        "protein_pct":    protein_pct,  # None when no logged meals
        "carbs_pct":      carbs_pct,
        "fat_pct":        fat_pct,
    }


def build_user_recap(
    conn,
    user_id: int,
    profile: Optional[dict],
    first_name: Optional[str],
) -> tuple[bytes, str]:
    """F-12: assemble the weekly recap PNG + caption for a user.

    Pulls last-7d meals + weight history + streak, computes stats, renders
    the PNG, and builds the caption. Used by both the on-demand ``/recap``
    command and the dashboard's "Share my week" button.

    Returns ``(png_bytes, caption)``. Raises on hard DB / render failures —
    callers wrap.
    """
    # Imports kept local to avoid cycles: lib.recap is leaf-level math, but
    # build_user_recap glues database + datehelpers, which sit higher up.
    from lib.database import get_meals_in_range, get_weight_history, get_streak
    from lib.datehelpers import now_user
    from lib.i18n import t as _i18n_t, locale_of

    locale = locale_of(profile)

    try:
        end_date_obj = now_user(profile).date() if profile else date.today()
    except Exception:
        end_date_obj = date.today()
    start_date_obj = end_date_obj - timedelta(days=6)

    meals_7d = get_meals_in_range(
        conn, user_id,
        start_date_obj.isoformat(),
        end_date_obj.isoformat(),
    )
    # The card is made to be shared: weigh-ins from Apple Health stay out of it.
    weights_recent = get_weight_history(conn, user_id, limit=20, imported=False)
    try:
        streak_row = get_streak(conn, user_id)
    except Exception:
        streak_row = None

    stats = compute_weekly_stats(
        meals_last_7d=meals_7d,
        weight_history_recent=weights_recent,
        streak_row=streak_row,
        end_date=end_date_obj,
    )
    png = render_recap_png(stats, first_name=first_name, locale=locale)

    # Caption nudges the user to forward — Telegram's native share button
    # does the rest of the heavy lifting.
    caption = _i18n_t(
        "recap.share_caption",
        locale=locale,
        streak=stats["streak"],
        avg=stats["avg_kcal"],
        days=stats["days_logged"],
    )
    return png, caption


def render_recap_png(stats: dict, first_name: Optional[str] = None, locale: str = "en") -> bytes:
    """Render the recap card. Returns PNG bytes (no temp file).

    The layout deliberately uses LARGE numbers on a dark canvas so the
    card reads on a phone screen at thumb-distance. Brand watermark sits
    in the bottom-right; subtle, not advertising.
    """
    from lib.i18n import t as _t
    img = Image.new("RGB", (W, H), _BG_TOP)
    draw = ImageDraw.Draw(img)

    # Vertical gradient — cheap two-stop linear blend.
    for y in range(H):
        t = y / max(1, H - 1)
        r = int(_BG_TOP[0] * (1 - t) + _BG_BOTTOM[0] * t)
        g = int(_BG_TOP[1] * (1 - t) + _BG_BOTTOM[1] * t)
        b = int(_BG_TOP[2] * (1 - t) + _BG_BOTTOM[2] * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))

    # Header — brand strip at top
    head_font = _try_truetype(48)
    name_font = _try_truetype(36)
    big_font  = _try_truetype(120)
    label_font = _try_truetype(34)
    sub_font  = _try_truetype(28)
    foot_font = _try_truetype(28)

    pad = 60
    y = pad

    # Brand
    draw.text((pad, y), "KusWise", font=head_font, fill=_GOLD)
    paste_kus_badge(img, 150, W - pad - 150, pad - 10)
    y += 70

    # User line
    if first_name:
        draw.text((pad, y), _t("recap.week_for", locale=locale, name=first_name), font=name_font, fill=_DIM)
    else:
        draw.text((pad, y), _t("recap.week_anonymous", locale=locale), font=name_font, fill=_DIM)
    y += 90

    # Note: bundled fallback fonts don't include emoji glyphs, so labels
    # are emoji-free here. The big numbers carry the visual hierarchy.
    #
    # Vertical budget on a 1080×1350 canvas:
    #   header (~220) + 4 stat blocks (~190 each) + bottom QR/footer (~330)
    # = 1310. Section spacing kept tight to leave room for the QR tile.

    big_font_mid = _try_truetype(96)   # slightly smaller "big" so 4 stats fit
    macro_font   = _try_truetype(60)   # macro line is one row, can be modest
    section_dy   = 190

    # Streak
    streak = stats.get("streak", 0)
    if streak == 1:
        streak_label = _t("recap.streak_singular", locale=locale)
    elif 2 <= streak <= 4:
        streak_label = _t("recap.streak_few", locale=locale, n=streak)
    else:
        streak_label = _t("recap.streak_many", locale=locale, n=streak)
    draw.text((pad, y), _t("recap.label_streak", locale=locale), font=label_font, fill=_ACCENT)
    draw.text((pad, y + 36), str(streak), font=big_font_mid, fill=_FG)
    draw.text((pad, y + 140), streak_label, font=sub_font, fill=_DIM)
    y += section_dy

    # Avg kcal
    draw.text((pad, y), _t("recap.label_avg_kcal", locale=locale), font=label_font, fill=_ACCENT)
    draw.text((pad, y + 36), f"{stats.get('avg_kcal', 0):,}".replace(",", " "),
              font=big_font_mid, fill=_FG)
    days = stats.get("days_logged", 0)
    if days == 0:
        days_label = _t("recap.days_logged_zero", locale=locale)
    elif days == 1:
        days_label = _t("recap.days_logged_singular", locale=locale)
    elif 2 <= days <= 4:
        days_label = _t("recap.days_logged_few", locale=locale, n=days)
    else:
        days_label = _t("recap.days_logged_many", locale=locale, n=days)
    draw.text((pad, y + 140), days_label, font=sub_font, fill=_DIM)
    y += section_dy

    # Weight delta
    delta = stats.get("weight_delta")
    if delta is not None:
        sign = "+" if delta > 0 else "-" if delta < 0 else "~"
        delta_str = _t("recap.weight_kg", locale=locale, sign=sign, val=f"{abs(delta):.1f}")
        draw.text((pad, y), _t("recap.label_weight_change", locale=locale), font=label_font, fill=_ACCENT)
        draw.text((pad, y + 36), delta_str, font=big_font_mid, fill=_FG)
        y += section_dy

    # Macro distribution — % of total kcal (4/4/9). Shown only when there's
    # actually macro data, otherwise we just skip and leave whitespace for
    # the QR tile below.
    p_pct = stats.get("protein_pct")
    c_pct = stats.get("carbs_pct")
    f_pct = stats.get("fat_pct")
    if p_pct is not None and c_pct is not None and f_pct is not None:
        draw.text((pad, y), _t("recap.label_macro_split", locale=locale), font=label_font, fill=_ACCENT)
        macros_str = _t("recap.macro_line", locale=locale, p=p_pct, c=c_pct, f=f_pct)
        draw.text((pad, y + 36), macros_str, font=macro_font, fill=_FG)
        draw.text((pad, y + 110), _t("recap.macros_subtitle", locale=locale), font=sub_font, fill=_DIM)

    # ----- Bottom row: QR (right) + footer text (left) -----
    qr_size = _QR_PX
    # QR rounded-corner backdrop: white tile with 14px padding on each side.
    qr_pad = 14
    tile_size = qr_size + qr_pad * 2
    tile_x = W - pad - tile_size
    tile_y = H - pad - tile_size
    # White rounded tile so the QR has high contrast even when Telegram
    # crunches the JPEG quality on share.
    draw.rounded_rectangle(
        [(tile_x, tile_y), (tile_x + tile_size, tile_y + tile_size)],
        radius=20, fill="white",
    )
    try:
        qr_img = _make_qr_image(_BOT_URL, target_px=qr_size)
        img.paste(qr_img, (tile_x + qr_pad, tile_y + qr_pad))
    except Exception:
        # Renderer must never crash on QR failure — drop it silently and
        # the white tile becomes a small blank square. Worst case is ugly,
        # not broken.
        pass

    # QR caption ("Scan → @kuswise_bot") right under the QR tile in white.
    qr_caption = _t("recap.qr_caption", locale=locale)
    cap_y = tile_y + tile_size + 8
    cap_bbox = draw.textbbox((0, 0), qr_caption, font=sub_font)
    cap_w = cap_bbox[2] - cap_bbox[0]
    cap_x = tile_x + (tile_size - cap_w) // 2
    if cap_y + 30 < H - pad:  # only show caption if it fits without overlap
        draw.text((cap_x, cap_y), qr_caption, font=sub_font, fill=_DIM)

    # Footer watermark on the left, vertically centered against the QR tile.
    foot_text = _t("recap.footer", locale=locale)
    foot_y = tile_y + tile_size // 2 - 16
    draw.text((pad, foot_y), foot_text, font=foot_font, fill=_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Stream I: weekly review text (RELEASE_2_0_PLAN N10, 4.4)
# ---------------------------------------------------------------------------
#
# Sent right after the recap PNG by ``api/cron_weekly_weight_checkin.py``.
# Behind the ``insights`` flag. The free tier gets a short review (days
# logged, average day score vs last week, best day, wellbeing, last week's
# goal and one goal for next week, all rule-based). Premium (or anyone
# while billing is off) also gets an AI review (one ``insight`` quota unit)
# and the "food -> wellbeing" patterns block (lib/patterns.py).

def _ins_t(key: str, locale: str, **kw) -> str:
    from lib import i18n as i18n_mod
    return i18n_mod.t(f"insights_i.{key}", locale=locale, **kw)


def _avg(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def week_stats(scores: dict[str, dict | None], d_from: date, d_to: date) -> dict:
    """Aggregates of ``lib.summary.day_score`` results over one week."""
    from lib.summary import TIP_FOCUSES
    days = {k: v for k, v in scores.items() if v and d_from.isoformat() <= k <= d_to.isoformat()}
    ratios: dict[str, list[float]] = {}
    for res in days.values():
        for p in res["parts"]:
            ratios.setdefault(p["key"], []).append(float(p["ratio"]))
    avg_ratio = {k: round(sum(v) / len(v), 3) for k, v in ratios.items()}
    focus_pool = {k: v for k, v in avg_ratio.items() if k in TIP_FOCUSES}
    focus = "keep"
    if focus_pool:
        k = min(focus_pool, key=lambda x: (focus_pool[x], TIP_FOCUSES.index(x)))
        if focus_pool[k] < 0.9:
            focus = k
    best = max(days.items(), key=lambda kv: (kv[1]["score"], kv[0]), default=None)
    worst = min(days.items(), key=lambda kv: (kv[1]["score"], kv[0]), default=None)
    avg = _avg([v["score"] for v in days.values()])
    return {
        "days_logged": len(days),
        "avg_score": round(avg) if avg is not None else None,
        "best": (best[0], best[1]["score"]) if best else None,
        "worst": (worst[0], worst[1]["score"]) if worst else None,
        "avg_ratio": avg_ratio,
        "focus": focus,
    }


def _last_goal(conn, user_id: int, end: date) -> dict | None:
    """The goal of the previous review (its week ended 5-9 days ago)."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT week_end, focus, goal, ratio FROM insight_weekly
               WHERE user_id = %s AND week_end >= %s AND week_end <= %s
               ORDER BY week_end DESC LIMIT 1""",
            (user_id, (end - timedelta(days=9)).isoformat(), (end - timedelta(days=5)).isoformat()),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {"week_end": row[0], "focus": row[1], "goal": row[2], "ratio": row[3]}


def _save_goal(conn, user_id: int, end: date, focus: str, goal: str,
               ratio: float | None, avg_score: int | None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO insight_weekly (user_id, week_end, focus, goal, ratio, avg_score)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, week_end) DO UPDATE SET
                   focus = EXCLUDED.focus, goal = EXCLUDED.goal,
                   ratio = EXCLUDED.ratio, avg_score = EXCLUDED.avg_score,
                   created_at = NOW()""",
            (user_id, end.isoformat(), focus, goal[:300], ratio, avg_score),
        )
    conn.commit()


def goal_worked(last: dict, this_week: dict) -> bool | None:
    focus = last.get("focus")
    if focus == "keep":
        return (this_week.get("avg_score") or 0) >= 60
    r = this_week["avg_ratio"].get(focus)
    if r is None:
        return None
    prev = last.get("ratio")
    return r >= 0.8 or (prev is not None and r >= float(prev) + 0.1)


def _wellbeing_week(conn, user_id: int, d_from: date, d_to: date) -> dict | None:
    """Days with a mark and days among them without a bad one. Only with
    health consent and stream F's reader."""
    from lib import patterns
    from lib.privacy import has_health_consent
    reader = patterns.wellbeing_reader()
    if reader is None or not has_health_consent(conn, user_id):
        return None
    notes = list(reader(conn, user_id, d_from, d_to) or [])
    if not notes:
        return None
    marked: dict[str, bool] = {}
    for n in notes:
        d = str(n.get("date"))[:10]
        marked[d] = marked.get(d, False) or patterns.is_bad_note(n)
    return {"marked_days": len(marked), "good_days": sum(1 for v in marked.values() if not v)}


def _goal_text(focus: str, locale: str) -> str:
    return _ins_t(f"goal_{focus}", locale)


def weekly_review(conn, user_id: int, end_date: date | None = None) -> str | None:
    """Text of the weekly review for the week ending ``end_date`` (the
    user's local today by default), or None (flag off, nothing logged).
    Stores the goal for next week in ``insight_weekly``."""
    import html
    from lib import i18n as i18n_mod
    from lib import summary
    from lib.database import get_profile
    from lib.datehelpers import format_date_long, now_user
    from lib.log import error

    if not summary.enabled(user_id):
        return None
    profile = get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    end = end_date or now_user(profile).date()
    start = end - timedelta(days=6)
    prev_start, prev_end = end - timedelta(days=13), end - timedelta(days=7)
    purpose = summary.purpose_of(conn, user_id, profile)
    no_numbers = summary.hide_numbers(conn, profile)
    scores = summary.score_days(conn, user_id, profile, prev_start, end,
                                summary.weight_purpose(purpose), no_numbers)
    this_week = week_stats(scores, start, end)
    if not this_week["days_logged"]:
        return None
    last_week = week_stats(scores, prev_start, prev_end)
    full = summary.full_access(conn, user_id)

    def day_label(d: str) -> str:
        dt = date.fromisoformat(d)
        return format_date_long(datetime(dt.year, dt.month, dt.day), locale)

    blocks: list[str] = [_ins_t("week_title", locale)]
    lines = [_ins_t("week_days_logged", locale, n=this_week["days_logged"])]
    if not no_numbers and this_week["avg_score"] is not None:
        if last_week["avg_score"] is not None:
            lines.append(_ins_t("week_avg_vs", locale, avg=this_week["avg_score"],
                                prev=last_week["avg_score"]))
        else:
            lines.append(_ins_t("week_avg", locale, avg=this_week["avg_score"]))
    if this_week["best"] and this_week["days_logged"] >= 2:
        lines.append(_ins_t("week_best_day", locale, day=day_label(this_week["best"][0])))
    wb = None
    try:
        wb = _wellbeing_week(conn, user_id, start, end)
    except Exception as exc:
        error("weekly_wellbeing_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
    if wb:
        lines.append(_ins_t("week_good_days", locale, good=wb["good_days"], marked=wb["marked_days"]))
    if summary.weight_purpose(purpose) and not no_numbers:
        try:
            entries = summary.weights_between(
                conn, user_id, prev_start.isoformat(), end.isoformat(), imported=False)
        except Exception:
            entries = []
        if len(entries) >= 2:
            delta = round(float(entries[-1]["kg"]) - float(entries[0]["kg"]), 1)
            lines.append(_ins_t("week_weight", locale, kg=entries[-1]["kg"],
                                delta=f"{delta:+.1f}"))
    blocks.append("\n".join(lines))

    try:
        last = _last_goal(conn, user_id, end)
    except Exception:
        last = None
        try:
            conn.rollback()
        except Exception:
            pass
    if last:
        worked = goal_worked(last, this_week)
        if worked is not None:
            blocks.append(_ins_t("week_goal_ok" if worked else "week_goal_retry", locale,
                                 goal=html.escape(str(last["goal"]), quote=False)))

    focus = this_week["focus"]
    goal = None
    if full and summary.consume_insight_quota(conn, user_id):
        try:
            from lib import day_notes
            from lib.openai_nutrition import generate_week_review
            facts = {
                "this_week": {k: this_week[k] for k in ("days_logged", "avg_score", "best", "worst",
                                                        "avg_ratio")},
                "previous_week": {k: last_week[k] for k in ("days_logged", "avg_score", "avg_ratio")},
                "wellbeing": wb,
                "day_notes": [{"date": n["date"], "text": n["text"][:day_notes.CONTEXT_CHARS]}
                              for n in day_notes.for_review(conn, user_id, start, end)][-10:] or None,
                "last_goal": ({"goal": last["goal"], "worked": goal_worked(last, this_week)}
                              if last else None),
                "purpose": purpose,
            }
            out = generate_week_review(
                facts, profile, focus=focus,
                language=summary.language_for_locale(locale),
                no_numbers=no_numbers, voice=summary.tone_voice(conn, profile),
            )
        except Exception as exc:
            error("weekly_review_ai_failed", exc=exc, user_id=user_id)
            out = None
        if out and summary.safe_ai_text(out[0]) and summary.safe_ai_text(out[1]):
            blocks.append(html.escape(out[0], quote=False))
            goal = out[1]
    if goal is None:
        goal = _goal_text(focus, locale)
    blocks.append(_ins_t("week_goal_line", locale, goal=html.escape(goal, quote=False)))

    if full:
        try:
            from lib import patterns
            block = patterns.patterns_block(
                patterns.find_patterns(conn, user_id, profile, end), locale)
            if block:
                blocks.append(block)
        except Exception as exc:
            error("weekly_patterns_failed", exc=exc, user_id=user_id)
            try:
                conn.rollback()
            except Exception:
                pass
    else:
        blocks.append(_ins_t("upsell_week", locale))

    try:
        _save_goal(conn, user_id, end, focus, goal, this_week["avg_ratio"].get(focus),
                   this_week["avg_score"])
    except Exception as exc:
        error("weekly_goal_save_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
    return "\n\n".join(blocks)


def send_weekly_review(conn, user_id: int, end_date: date | None = None) -> bool:
    """Build and send the weekly review; True when Telegram accepted it.
    Called by the weekly cron after the recap PNG (``# stream I`` block)."""
    text = weekly_review(conn, user_id, end_date)
    if not text:
        return False
    from lib.cronkit import send_with_autoblock
    from lib.handlers.insights import weekly_keyboard
    from lib.database import get_profile
    markup = weekly_keyboard(conn, user_id, get_profile(conn, user_id) or {})
    return send_with_autoblock(conn, user_id, text, markup) == "sent"
