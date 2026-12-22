"""Read-only product help. No model call, external lookup, or mutation."""

from __future__ import annotations

import json
import re
from pathlib import Path

from lib import config
from lib.i18n import t
from lib.memory import alarm_symptoms


def _pattern(source):
    return re.compile(r"(?<!\w)(?:" + source + ")")


_rules = json.loads(
    (Path(__file__).parent / "data" / "product_topics.json").read_text(encoding="utf-8")
)
_channels = {key: _pattern(value) for key, value in _rules.pop("channels").items()}
_topics = {key: _pattern(value) for key, value in _rules.pop("topics").items()}
_gates = {key: _pattern(value) for key, value in _rules.items()}
_CHAT = {
    "text": "chat-food",
    "voice": "chat-food",
    "photo": "chat-food",
    "draft": "chat-draft",
    "repeat": "chat-history",
    "navigate": "chat-profile",
    "quick": "chat-profile",
    "numbers": "chat-profile",
    "water": "chat-water",
    "reminders": "chat-reminders",
    "language": "chat-language",
    "ask": "chat-ask",
    "memory": "chat-memory",
    "report": "chat-report",
    "link": "chat-report",
    "menu": "chat-scan",
    "barcode": "chat-scan",
    "open": "chat-start",
    "export": "chat-export",
    "consent": "chat-consent",
    "delete": "chat-delete",
}
_APPLE_HEALTH = re.compile(r"apple health|healthkit|apple watch|apple здоров")  # noqa: i18n
_PHONE = {"signout", "connect", "push"}
_COMMON = {"plan", "bot", "renewal"}


def lookup(question: str, origin: str) -> tuple[str, str] | None:
    """Return guide and article ID, or leave non-product questions to Kus."""
    if (
        not question
        or len(question) > 1000
        or question.lstrip().startswith("/")
        or alarm_symptoms(question)
    ):
        return None
    text = re.sub(r"[^\w]+", " ", question.casefold().replace("\u02bc", " ")).strip()
    hits = {k for k, pattern in _gates.items() if pattern.search(text)}
    if hits & {"ignore", "food_question"}:
        return None
    if "overview" in hits:
        return "", "overview"
    channels = [key for key, pattern in _channels.items() if pattern.search(text)]
    explicit = bool(channels or "brand" in hits)
    question_like = "question" in hits or "?" in question
    if not question_like:
        return None
    if len(channels) > 1 and "iphone" in channels and "tma" in channels:
        return "", "clarify"
    channel = channels[0] if channels else origin
    topic = next((k for k, pattern in _topics.items() if pattern.search(text)), None)
    action = bool(hits & {"controls", "operation"})
    if "unsupported" in hits and (
        explicit or action or "application" in hits or "integration" in hits
    ):
        return "", "unknown"
    if "list_intake" in hits and topic in {"navigate", "text", "water", "repeat"}:
        return None
    if "application" in hits and not channels and origin == "chat":
        return "", "clarify"
    if "find_entry" in hits and topic in {"text", "navigate", "repeat"}:
        return (channel, "chat-history" if channel == "chat" else "edit")
    if topic == "open" and "brand" in hits and channel == "chat" and not channels:
        channel = "tma"
    if topic == "goals" and _topics["water"].search(text):
        topic = "water"
    if not topic:
        if _gates["ambiguous"].fullmatch(text):
            return "", "clarify"
        if explicit:
            return "", "unknown"
        if (
            "controls" in hits
            and len(text.split()) <= 3
            and text.endswith((" it", " this"))
        ):
            return "", "clarify"
        return None
    # Keep food advice, journal lookups and personal history in the existing flow.
    # The diary is both an app destination and the user's food history.
    # Require navigation intent instead of matching its name alone.
    if topic == "navigate":
        if "personal" in hits or not (action or "locate" in hits or "navigation" in hits):
            return None
    elif topic in {
        "water",
        "weight",
        "training",
        "wellbeing",
        "allergens",
        "text",
        "portion",
        "progress",
        "dinner",
    }:
        if not (action or "locate" in hits) or "personal" in hits:
            return None
    elif topic == "memory":
        if not (action or explicit or "remember" in hits or "locate" in hits):
            return None
    elif (
        not action
        and not explicit
        and topic
        not in {
            "renewal",
            "premium",
            "login",
            "language",
            "numbers",
            "quick",
            "draft",
            "barcode",
            "voice",
            "photo",
            "reminders",
            "push",
            "signout",
            "connect",
            "report",
            "week",
            "bot",
            "open",
            "plan",
            "invite",
        }
    ):
        return None
    if topic in _PHONE:
        channel = "iphone"
    elif topic in _COMMON:
        channel = "chat"
    elif channel == "chat":
        if topic in _CHAT and not (topic == "language" and "theme" in hits):
            topic = _CHAT[topic]
        else:
            channel = "tma"
    return channel, topic


def answer(conn, profile, question: str, origin: str, locale: str) -> str | None:
    match = lookup(question, origin)
    if not match:
        return None
    channel, topic = match
    if topic == "unknown" and _APPLE_HEALTH.search(question.casefold()):
        from lib import apple_health

        if apple_health.available(profile, (profile or {}).get("user_id") or 0):
            return t("product_help.apple_health", locale=locale)
    if not channel:
        return t("product_help." + topic, locale=locale)
    key = f"product_help.{channel}.{topic}"
    if topic in {"water", "weight"}:
        from lib.summary import hide_numbers

        if hide_numbers(conn, profile):
            key = f"product_help.{topic}_words"
    text = t(key, locale=locale)
    if key == text:
        return t("product_help.unknown", locale=locale)
    if channel == "iphone" and origin != "iphone" and topic != "open":
        text = t("product_help.preview", locale=locale) + "\n\n" + text
    elif channel == "tma" and origin == "chat" and topic != "open":
        text = t("product_help.mini", locale=locale) + "\n\n" + text
    # The help centre uses the public bot. Keep deep links inside this deployment.
    bot = config.TELEGRAM_BOT_USERNAME.strip().lstrip("@")
    if re.fullmatch(r"[a-zA-Z0-9_]{5,32}", bot):
        text = text.replace("t.me/kuswise_bot", f"t.me/{bot}").replace(
            "@kuswise_bot", f"@{bot}"
        )
    return text
