"""Extension points shared by the 2.0 workstreams (see WORKSTREAMS.md).

Some features of one stream must show up inside code another stream owns:
wellbeing buttons (F) and dish-variant buttons (K) on the meal card (E),
the image router (K) in front of meal analysis (E), the spend cap (C) in
front of every OpenAI call (H owns the client). Instead of editing each
other's files, the providing stream registers a function here and the
owning stream calls the point.

Registered points (keep this table in sync; the test checks it):

==========================  =========  ==========  ==============================
point                       called by  provided by contract
==========================  =========  ==========  ==============================
``meal_card.extra_rows``    E          F, K        ``fn(meal: dict, profile: dict)
                                                   -> list[list[button dict]]``;
                                                   rows appended to the card
``meal_card.footer``        E          F           ``fn(meal: dict, profile: dict)
                                                   -> str | None``; text lines
                                                   appended under the card
``photo.route``             E          K           ``fn(update_ctx: dict) -> bool``;
                                                   True = photo handled, stop
``openai.before_call``      openai_    C           ``fn(model: str, kind: str)``;
                            client                 raise to block the call
``summary.sections``        B, I       I, F        ``fn(user_id, day, profile)
                                                   -> str | None``
==========================  =========  ==========  ==============================

A provider registers at import time of its own module; the owner imports
the provider modules it expects (guarded by the feature flag) before
calling the point. Hook errors are isolated: one failing provider is
logged and skipped, it never breaks the owner's flow, except
``openai.before_call`` where raising is the intended way to block.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable

POINTS: frozenset[str] = frozenset({
    "meal_card.extra_rows",
    "meal_card.footer",
    "photo.route",
    "openai.before_call",
    "summary.sections",
})

_registry: dict[str, list[Callable[..., Any]]] = defaultdict(list)


def register(point: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Add ``fn`` to ``point``. Idempotent per function. Usable as decorator
    via ``functools.partial(register, point)`` or plainly."""
    if point not in POINTS:
        raise KeyError(f"unknown hook point: {point}")
    if fn not in _registry[point]:
        _registry[point].append(fn)
    return fn


def providers(point: str) -> list[Callable[..., Any]]:
    if point not in POINTS:
        raise KeyError(f"unknown hook point: {point}")
    return list(_registry[point])


def _log_failure(point: str, fn: Callable[..., Any], exc: Exception) -> None:
    try:
        from lib.log import error
        error("hook_failed", exc=exc, point=point, provider=getattr(fn, "__qualname__", repr(fn)))
    except Exception:
        pass


def collect(point: str, *args: Any, **kwargs: Any) -> list[Any]:
    """Call every provider; return their non-None results in order.
    A provider that raises is logged and skipped."""
    out = []
    for fn in providers(point):
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:  # isolate providers from the owner's flow
            _log_failure(point, fn, exc)
            continue
        if result is not None:
            out.append(result)
    return out


def first_true(point: str, *args: Any, **kwargs: Any) -> bool:
    """Call providers until one returns True (e.g. ``photo.route``)."""
    for fn in providers(point):
        try:
            if fn(*args, **kwargs) is True:
                return True
        except Exception as exc:
            _log_failure(point, fn, exc)
    return False


def run_guards(point: str, *args: Any, **kwargs: Any) -> None:
    """Call every provider and let exceptions propagate (blocking guards,
    e.g. ``openai.before_call``)."""
    for fn in providers(point):
        fn(*args, **kwargs)


def _reset_for_tests() -> None:
    _registry.clear()
