"""Lightweight i18n shim (F-2).

Strings live in JSON dictionaries under ``lib/i18n/dict_<lang>.json``::

    t("welcome", lang="en", name="Vic")  # "Welcome, Vic!"

Lookup order: requested ``lang`` → primary (``uk``) → key itself.

This module is intentionally minimal — no compiled message catalogs, no
plural support, no gettext. The bot has ~hundreds of strings; this is the
framework for migration. Drop in ``gettext`` later if scale demands.
"""
import json
import os
from typing import Any

_HERE = os.path.dirname(__file__)
_PRIMARY = "uk"      # legacy strings live here
_SUPPORTED = ("en", "uk")
_dictionaries: dict[str, dict[str, str]] = {}


def namespace_files(lang: str) -> list[str]:
    """Per-workstream string files: ``lib/i18n/<lang>/<namespace>.json``.

    2.0 work runs in parallel sessions; each one adds its strings to its own
    namespace file so nobody edits the shared ``dict_<lang>.json`` at the same
    time. Sorted for a deterministic load order.
    """
    folder = os.path.join(_HERE, lang)
    if not os.path.isdir(folder):
        return []
    return sorted(
        os.path.join(folder, name)
        for name in os.listdir(folder)
        if name.endswith(".json")
    )


def _load(lang: str) -> dict[str, str]:
    """``dict_<lang>.json`` merged with every namespace file for ``lang``.

    A key defined twice (in the base dict and a namespace file, or in two
    namespace files) raises: silent overrides between parallel workstreams
    are exactly the bug this split exists to prevent.
    """
    if lang in _dictionaries:
        return _dictionaries[lang]
    merged: dict[str, str] = {}
    sources = [os.path.join(_HERE, f"dict_{lang}.json")] + namespace_files(lang)
    for path in sources:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
        except FileNotFoundError:
            continue
        dupes = sorted(set(merged) & set(data))
        if dupes:
            raise ValueError(f"i18n: keys defined twice ({os.path.basename(path)}): {dupes[:5]}")
        merged.update(data)
    _dictionaries[lang] = merged
    return merged


def t(key: str, locale: str | None = None, **kwargs: Any) -> str:
    """Look up ``key`` in ``locale``, falling back to the primary lang then key.

    ``locale`` is the user's language ('en' or 'uk'). It's named ``locale``
    rather than ``lang`` so a template can include a ``{lang}`` placeholder
    without colliding with the function's own keyword argument.
    """
    locale = locale or _PRIMARY
    candidates = (locale, _PRIMARY) if locale != _PRIMARY else (_PRIMARY,)
    for cand in candidates:
        d = _load(cand)
        if key in d:
            template = d[key]
            try:
                return template.format(**kwargs) if kwargs else template
            except (KeyError, IndexError):
                return template
    return key


def supported_langs() -> tuple[str, ...]:
    return _SUPPORTED


def locale_of(profile: Any) -> str:
    """Return the user's locale code from a profile dict; default ``'en'``.

    Convenience wrapper for the very common pattern
    ``(profile or {}).get("lang") or "en"`` repeated at every send_message
    site. Centralizing it makes the call sites readable and the default
    swappable in one place.
    """
    if not isinstance(profile, dict):
        return "en"
    lang = profile.get("lang")
    if lang in _SUPPORTED:
        return lang
    return "en"


def normalize_lang(code: str | None) -> str:
    """Map a Telegram ``language_code`` to a supported ``lang``.

    Slavic codes (``uk`` / ``uk-UA`` / ``ua`` / ``ru`` / ``be``) → ``uk`` —
    cross-Slavic mutual readability is high, and Ukrainian is the bot's
    native locale. Everything else → ``en``. Empty / None → ``en``.

    NOTE: the auto-detect is just a default. Every new user still sees
    the F-2b language-confirm step (onboarding step zero) and can override
    with one tap. ``/language`` flips it later on demand.
    """
    if not code:
        return "en"
    base = code.lower().split("-", 1)[0].split("_", 1)[0]
    if base in ("uk", "ua", "ru", "be"):
        return "uk"
    return "en"
