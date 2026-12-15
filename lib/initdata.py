"""Telegram WebApp initData verification.

Telegram signs every WebApp launch payload with HMAC-SHA256 keyed by the bot
token. Validating it server-side is the only way to trust the user_id we
read from the Mini App — without this check anyone could POST a forged
``initData`` and act on behalf of any user_id they want.

Used by:
    - api/barcode.py      (F-8 — scanned EAN)
    - api/scan.py         (F-8 — scanner Mini App page)
    - api/dashboard.py    should call this too instead of its own copy
                          (FIX_PLAN 2.8 — one implementation; stream J)

Spec: https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.parse
from typing import Optional

from lib.config import ALLOWED_USER_IDS, TELEGRAM_BOT_TOKEN


def _max_age_from_env() -> int:
    try:
        value = int(os.environ.get("INIT_DATA_MAX_AGE_S") or 3600)
    except ValueError:
        return 3600
    return value if value > 0 else 3600


# How old a Telegram-signed initData may be (FIX_PLAN 2.8). It was 24 h: a
# leaked or logged initData stayed a valid login for a day. One hour covers
# a normal Mini App session; reopening the Mini App signs a fresh one.
# Override with INIT_DATA_MAX_AGE_S.
INIT_DATA_MAX_AGE = _max_age_from_env()
# Tolerated clock skew for an auth_date slightly in the future.
_FUTURE_SKEW_S = 300


def verify_init_data(init_data: str) -> Optional[dict]:
    """Validate Telegram WebApp initData. Returns the parsed user dict on
    success, or ``None`` for any verification failure.

    The returned dict is whatever Telegram packed into the ``user`` field —
    typically ``{id, first_name, last_name?, username?, language_code?, ...}``.
    Callers should treat ``id`` as the source of truth for the user.
    """
    if not init_data or not TELEGRAM_BOT_TOKEN:
        return None

    pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    params = dict(pairs)

    received_hash = params.pop("hash", None)
    if not received_hash:
        return None
    # Newer clients also send an Ed25519 ``signature`` (third-party
    # validation). It is part of the data-check string like any other field
    # except ``hash``, so it stays in ``params``.

    try:
        auth_date = int(params.get("auth_date", "0"))
    except ValueError:
        return None
    age = time.time() - auth_date
    if auth_date <= 0 or age > INIT_DATA_MAX_AGE or age < -_FUTURE_SKEW_S:
        return None

    data_check_string = "\n".join(
        f"{k}={params[k]}" for k in sorted(params.keys())
    )

    secret_key = hmac.new(
        b"WebAppData", TELEGRAM_BOT_TOKEN.encode("utf-8"), hashlib.sha256
    ).digest()
    calculated_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        return None

    user_json = params.get("user", "")
    if not user_json:
        return None

    try:
        user = json.loads(user_json)
    except (TypeError, ValueError):
        return None

    if not isinstance(user, dict):
        return None
    user_id = user.get("id")
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return None
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        return None

    return user
