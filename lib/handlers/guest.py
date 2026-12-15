"""Stream J — @KusWise in any chat (N28, guest mode, Bot API 10.0).

When someone mentions the bot in a chat the bot is not in (or replies to
its message there), Telegram sends a separate ``guest_message`` update. The
bot sees only that message and the one it replies to, and may answer
**once** with ``answerGuestQuery`` — the answer is visible to everyone in
the chat (PLATFORM_CHECKS.md §7).

What we do
    * a photo in the mention or in the replied-to message → quick calorie
      estimate from the photo; if Telegram does not let us download it
      (not confirmed for guest messages) → "send me the photo in a private
      chat" with a deep link;
    * text (the mention, or the replied-to message) → estimate from text;
    * nothing to estimate → a one-line how-to.

What we never do: save anything to a diary, mention the caller's own data,
read the chat (we cannot), answer bots (loop protection, required by the
platform). Every estimate costs one ``guest_query`` quota unit of the
caller (``lib/quotas.py``); the global spend cap applies as usual.

Behind the ``growth`` flag of the *caller*; with the flag off the update
is dropped silently. Guest mode itself is switched on by the owner in
BotFather (``assets/botfather/README.md``).
"""
from __future__ import annotations

import html as _html
import re
from typing import Any

from lib import flags
from lib.config import TELEGRAM_BOT_USERNAME, language_for_locale
from lib.i18n import normalize_lang, t
from lib.log import error, info

FLAG = "growth"
QUOTA_ACTION = "guest_query"
START_PARAM = "guest"          # t.me/<bot>?start=guest — attribution
MAX_TEXT_CHARS = 500


def _tg(method: str, payload: dict) -> dict:
    from lib.telegram_helpers import _call
    return _call(method, json=payload, timeout=10)


def deep_link() -> str:
    bot = TELEGRAM_BOT_USERNAME or "kuswise_bot"
    return f"https://t.me/{bot}?start={START_PARAM}"


def _strip_mention(text: str) -> str:
    bot = re.escape(TELEGRAM_BOT_USERNAME or "kuswise_bot")
    return re.sub(rf"@{bot}\b", "", text or "", flags=re.I).strip()


def _largest_photo(msg: dict | None) -> dict | None:
    photos = (msg or {}).get("photo") or []
    if not isinstance(photos, list) or not photos:
        doc = (msg or {}).get("document") or {}
        if str(doc.get("mime_type") or "").startswith("image/"):
            return doc
        return None
    return max(photos, key=lambda p: (p.get("width") or 0) * (p.get("height") or 0))


def _texts(msg: dict) -> tuple[str, str]:
    """(the mention's own text without @bot, the replied-to text)."""
    own = _strip_mention(msg.get("text") or msg.get("caption") or "")
    reply = msg.get("reply_to_message") or {}
    replied = (reply.get("text") or reply.get("caption") or "").strip()
    return own[:MAX_TEXT_CHARS], replied[:MAX_TEXT_CHARS]


def _num(v: Any) -> int:
    try:
        return int(round(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def format_estimate(analysis: dict, locale: str) -> str:
    n = analysis.get("nutrition") or {}
    dish = _html.escape(str(analysis.get("dish_name") or analysis.get("description") or "")[:80])
    return t("growth_j.guest_estimate", locale=locale,
             dish=dish or t("growth_j.guest_dish_unknown", locale=locale),
             kcal=_num(n.get("calories")), protein=_num(n.get("protein_g")),
             carbs=_num(n.get("carbs_g")), fat=_num(n.get("fat_g")))


def _answer(query_id: str, text: str, locale: str, title: str) -> dict:
    """``answerGuestQuery`` with one article: the text and an "open
    KusWise" button (deep link into a private chat)."""
    result = {
        "type": "article",
        "id": "kw",
        "title": title[:64],
        "input_message_content": {
            "message_text": text[:4096],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        },
        "reply_markup": {"inline_keyboard": [[
            {"text": t("growth_j.guest_btn_open", locale=locale), "url": deep_link()},
        ]]},
    }
    resp = _tg("answerGuestQuery", {"guest_query_id": query_id, "result": result})
    if not (isinstance(resp, dict) and resp.get("ok")):
        error("guest_answer_failed", description=(resp or {}).get("description")
              if isinstance(resp, dict) else None)
    return resp


def handle_update(update: dict) -> bool:
    """Webhook entry. True when the update was a guest message (handled or
    deliberately ignored), False when it is not ours."""
    msg = update.get("guest_message")
    if not isinstance(msg, dict):
        return False
    query_id = msg.get("guest_query_id")
    caller = msg.get("guest_bot_caller_user") or msg.get("from") or {}
    uid = caller.get("id")
    if not query_id or not uid:
        return True
    if caller.get("is_bot"):
        return True  # never answer bots: no bot-to-bot loops
    if not flags.is_enabled(FLAG, uid):
        return True
    locale = normalize_lang(caller.get("language_code"))
    conn = None
    try:
        from lib.database import claim_update, get_conn, init_db
        conn = get_conn()
        init_db(conn)
        try:
            if not claim_update(conn, update.get("update_id")):
                return True  # redelivered — already answered
        except Exception as exc:
            error("guest_claim_failed", exc=exc)
        answer_guest(conn, query_id, uid, msg, locale)
    except Exception as exc:
        error("guest_update_failed", exc=exc, user_id=uid)
        try:
            _answer(query_id, t("growth_j.guest_failed", locale=locale), locale,
                    t("growth_j.guest_title", locale=locale))
        except Exception:
            pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return True


def answer_guest(conn, query_id: str, uid: int, msg: dict, locale: str) -> str:
    """Decide and send the one answer. Returns what happened (for tests and
    logs): ``help``, ``quota``, ``photo_unavailable``, ``photo``, ``text``,
    ``not_food``."""
    from lib import quotas
    from lib.openai_vision import analyze_photo, analyze_text
    from lib.telegram_helpers import TelegramFileError, get_file_bytes

    title = t("growth_j.guest_title", locale=locale)
    photo = _largest_photo(msg) or _largest_photo(msg.get("reply_to_message"))
    own, replied = _texts(msg)
    description = "\n".join(x for x in (replied, own) if x).strip()

    if not photo and not description:
        _answer(query_id, t("growth_j.guest_help", locale=locale,
                            bot=TELEGRAM_BOT_USERNAME or "kuswise_bot"), locale, title)
        return "help"

    q = quotas.consume(conn, uid, QUOTA_ACTION)
    if not q.allowed:
        text = quotas.rejection_text(q, QUOTA_ACTION, locale) or t("growth_j.guest_failed", locale=locale)
        _answer(query_id, text + "\n\n" + t("growth_j.guest_more_in_dm", locale=locale), locale, title)
        return "quota"

    language = language_for_locale(locale)
    if photo:
        if quotas.photo_too_large(photo):
            _answer(query_id, t("growth_j.guest_photo_in_dm", locale=locale), locale, title)
            return "photo_unavailable"
        try:
            image = get_file_bytes(photo["file_id"], max_bytes=quotas.MAX_PHOTO_BYTES)
        except (TelegramFileError, ValueError, KeyError) as exc:
            info("guest_photo_unavailable", reason=type(exc).__name__)
            _answer(query_id, t("growth_j.guest_photo_in_dm", locale=locale), locale, title)
            return "photo_unavailable"
        analysis, _raw = analyze_photo(image, language=language)
        kind = "photo"
    else:
        analysis, _raw = analyze_text(description, language=language)
        kind = "text"

    nutrition = (analysis or {}).get("nutrition") or {}
    if not analysis or _num(nutrition.get("calories")) <= 0:
        _answer(query_id, t("growth_j.guest_not_food", locale=locale), locale, title)
        return "not_food"
    text = format_estimate(analysis, locale) + "\n\n" + t("growth_j.guest_disclaimer", locale=locale)
    _answer(query_id, text, locale, title)
    return kind
