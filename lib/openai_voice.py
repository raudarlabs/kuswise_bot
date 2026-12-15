"""Voice-note transcription (Telegram OGG/Opus → text)."""
from __future__ import annotations

from lib.config import OPENAI_MODEL_TRANSCRIBE
from lib.openai_client import get_client, guard


# Short UA-dish hint biases the transcriber toward common Ukrainian food
# names. Only sent for Ukrainian-locale users — for English speakers it
# would pull the transcript toward the wrong language.
_UA_DISH_PROMPT = (
    "борщ вареники голубці деруни сирники капусняк котлета гречка окрошка "  # noqa: i18n
    "плов холодець пельмені млинці запіканка салат олів'є"  # noqa: i18n
)


def _transcription_kwargs(model: str, locale: str) -> dict:
    """Model-specific language / hint parameters.

    gpt-transcribe takes a ``languages`` list (sent via ``extra_body`` — the
    pinned SDK predates the field) and rejects the singular ``language``;
    whisper-1 takes the singular ``language``. Locale is the user's bot
    language ("uk" / "en"); previously every user was forced to Ukrainian.
    """
    lang = "en" if locale == "en" else "uk"
    kwargs: dict = {}
    if lang == "uk":
        kwargs["prompt"] = _UA_DISH_PROMPT
    if model.startswith("whisper"):
        kwargs["language"] = lang
    else:
        kwargs["extra_body"] = {"languages": [lang]}
    return kwargs


def transcribe_voice(audio_bytes: bytes, filename: str = "voice.ogg", locale: str = "uk") -> str:
    """Transcribe Telegram OGG/Opus voice bytes in the user's language."""
    guard(OPENAI_MODEL_TRANSCRIBE, "transcribe")
    resp = get_client().audio.transcriptions.create(
        model=OPENAI_MODEL_TRANSCRIBE,
        file=(filename, audio_bytes, "audio/ogg"),
        **_transcription_kwargs(OPENAI_MODEL_TRANSCRIBE, locale),
    )
    return (getattr(resp, "text", "") or "").strip()
