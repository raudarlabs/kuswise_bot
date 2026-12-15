"""Streaming replies with ``sendMessageDraft`` (N24, RELEASE_2_0_PLAN 3.15).

Bot API 9.3 added ``sendMessageDraft(chat_id, draft_id, text, …)``: the
client shows a "being typed" bubble whose text the bot updates while the
answer is generated (9.5 opened it to every bot, private chats only). The
draft is ephemeral — the finished answer is still sent with
``sendMessage``.

Usage, with any iterable of text pieces (e.g. a streamed model reply)::

    stream = DraftStream(chat_id)
    for piece in pieces:
        stream.append(piece)
    stream.finish(reply_markup=kb)      # the real message, returns its response

or as a progress indicator while something slow runs::

    stream = DraftStream(chat_id)
    stream.show(t("diary_e.analyzing_photo", locale=loc))
    ...
    stream.finish(card_text, reply_markup=kb)

Fallback: when Telegram refuses the draft (old API, group chat, method
unknown) the stream silently stops drafting and ``finish`` sends the
normal message, so callers never need two code paths. A "method not
found" answer disables drafts for the rest of the process.

Owned by stream E. ``lib/telegram_helpers.py`` (stream A) is not changed:
this module calls its transport ``_call`` and ``send_message``.
"""
from __future__ import annotations

import random
import time
from typing import Iterable

from lib import telegram_helpers as tg

MIN_INTERVAL_S = 0.6      # Telegram rate-limits edits; ~2 updates/s is plenty
MIN_GROWTH_CHARS = 24     # don't redraw for one more word
MAX_DRAFT_CHARS = 4096

_disabled_for_process = False


def _api_missing(resp) -> bool:
    desc = str((resp or {}).get("description") or "").lower()
    return (resp or {}).get("error_code") == 404 or "method not found" in desc


class DraftStream:
    def __init__(self, chat_id: int, *, clock=time.monotonic):
        self.chat_id = chat_id
        self.draft_id = random.randint(1, 2**31 - 1)
        self.text = ""
        self.active = not _disabled_for_process
        self.drafts_sent = 0
        self._clock = clock
        self._last_at: float | None = None
        self._last_len = 0

    # -- drafting --

    def _push(self, text: str) -> None:
        global _disabled_for_process
        if not self.active or not text.strip():
            return
        resp = tg._call("sendMessageDraft", json={
            "chat_id": self.chat_id,
            "draft_id": self.draft_id,
            "text": text[:MAX_DRAFT_CHARS],
            "parse_mode": "HTML",
        })
        if isinstance(resp, dict) and resp.get("ok"):
            self.drafts_sent += 1
            self._last_at = self._clock()
            self._last_len = len(text)
            return
        self.active = False
        if _api_missing(resp):
            _disabled_for_process = True

    def show(self, text: str) -> None:
        """Replace the draft with ``text`` now (status lines, e.g.
        "Looking at the photo…")."""
        self.text = text or ""
        self._push(self.text)

    def update(self, full_text: str) -> None:
        """Set the whole text so far; redraws at most every
        ``MIN_INTERVAL_S`` and only when the text grew noticeably."""
        self.text = full_text or ""
        if not self.active:
            return
        if self._last_at is not None:
            if self._clock() - self._last_at < MIN_INTERVAL_S:
                return
            if len(self.text) - self._last_len < MIN_GROWTH_CHARS:
                return
        self._push(self.text)

    def append(self, piece: str) -> None:
        """Add a streamed piece (see ``update``)."""
        if piece:
            self.update(self.text + piece)

    # -- the real message --

    def finish(self, text: str | None = None, reply_markup: dict | None = None) -> dict:
        """Send the final message (``text`` or everything appended)."""
        final = self.text if text is None else text
        return tg.send_message(self.chat_id, final, reply_markup=reply_markup)


def stream_text(chat_id: int, pieces: Iterable[str], reply_markup: dict | None = None,
                *, transform=None) -> dict:
    """Draft ``pieces`` as they arrive, then send the whole text once.
    ``transform`` (e.g. HTML escaping of model text) is applied to the
    accumulated text before every draft and before the final send."""
    stream = DraftStream(chat_id)
    raw = ""
    for piece in pieces:
        raw += piece or ""
        stream.update(transform(raw) if transform else raw)
    final = transform(raw) if transform else raw
    return stream.finish(final, reply_markup=reply_markup)


def _reset_for_tests() -> None:
    global _disabled_for_process
    _disabled_for_process = False
