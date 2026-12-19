"""Login to the KusWise iPhone app through Telegram (flag ``app_login``).

The flow (contract in KUSWISE_APP_API.md, "Login"):

1. The app keeps a random PKCE ``verifier`` and opens
   ``t.me/<bot>?start=al_<challenge>``, ``challenge = b64url(sha256(verifier))``.
2. The bot (``start_login``) stores a one-time code bound to the Telegram user
   and the challenge, and sends a URL button ``https://<host>/app-login?c=<code>``.
   The code goes bot -> phone, so a login link sent by someone else gives them
   nothing: they would need the code, which only the victim's chat receives.
3. The app calls ``auth_exchange {code, verifier}`` without auth. ``exchange``
   burns the code on the first try (right or wrong verifier) and returns a
   Bearer token. The chat gets a "new login" notice with a button that ends
   every app session (``revoke_all``).
4. ``user_for_token`` turns ``Authorization: Bearer <token>`` into the same
   user dict ``tma`` initData gives.

Only SHA-256 hashes of codes and tokens are stored.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

FLAG = "app_login"
START_PREFIX = "al_"
# /start ak_<challenge>: the same PKCE flow, to join an Apple-only account
# to this Telegram account (lib/apple_login.py). Works for any Telegram
# user, even one with no profile yet.
LINK_PREFIX = "ak_"
PURPOSES = ("login", "link")
CALLBACK_PREFIX = "al:"
CODE_TTL_MIN = 5
TOKEN_DAYS = 90
TOUCH_EVERY = timedelta(hours=1)
EXCHANGE_PER_MINUTE = 10
DEVICE_MAX = 80

_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,100}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,200}$")


def enabled(user_id: int | None) -> bool:
    from lib import flags
    return flags.is_enabled(FLAG, user_id)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def challenge_of(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def parse_start(payload: str) -> str | None:
    """``al_<challenge>`` from a /start payload -> the challenge, else None."""
    if not payload.startswith(START_PREFIX):
        return None
    challenge = payload[len(START_PREFIX):]
    return challenge if _CHALLENGE_RE.match(challenge) else None


def parse_link_start(payload: str) -> str | None:
    """``ak_<challenge>`` (join an Apple-only account) -> the challenge."""
    if not payload.startswith(LINK_PREFIX):
        return None
    challenge = payload[len(LINK_PREFIX):]
    return challenge if _CHALLENGE_RE.match(challenge) else None


def valid_code(code: str) -> bool:
    return bool(_CODE_RE.match(code or ""))


def start_login(conn, user_id: int, challenge: str, purpose: str = "login") -> str:
    """A fresh one-time code for ``user_id``; older unused codes of the user
    die, so only the newest button works. ``purpose``: ``login`` or
    ``link`` (a code of one kind never works for the other)."""
    if purpose not in PURPOSES:
        raise ValueError(purpose)
    code = secrets.token_urlsafe(32)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM app_login_codes WHERE user_id = %s AND used_at IS NULL", (user_id,))
        cur.execute("DELETE FROM app_login_codes WHERE created_at < now() - INTERVAL '1 day'")
        cur.execute("INSERT INTO app_login_codes (code_hash, user_id, challenge, purpose) "
                    "VALUES (%s, %s, %s, %s)", (_hash(code), user_id, challenge, purpose))
    conn.commit()
    return code


def redeem(conn, code: str, verifier: str, purpose: str = "login") -> int | None:
    """The Telegram user id behind a live code of ``purpose`` and the
    matching verifier, else None. The code is used up either way, so a
    wrong verifier cannot be retried against it."""
    if not valid_code(code) or not _VERIFIER_RE.match(verifier or ""):
        return None
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE app_login_codes SET used_at = now() WHERE code_hash = %s AND used_at IS NULL "
            f"AND created_at > now() - INTERVAL '{CODE_TTL_MIN} minutes' RETURNING user_id, challenge, purpose",
            (_hash(code),),
        )
        row = cur.fetchone()
    conn.commit()
    if not row or not hmac.compare_digest(str(row[1]), challenge_of(verifier)):
        return None
    row_purpose = row[2] if len(row) > 2 else "login"
    if row_purpose != purpose and not (purpose == "link" and row_purpose == LINK_RETRY):
        return None
    return int(row[0])


# A join code answered with "both diaries have meals" works once more, for
# the same request with the person's choice of diary (reopen_link).
LINK_RETRY = "link_retry"


def reopen_link(conn, code: str) -> None:
    if not valid_code(code):
        return
    with conn.cursor() as cur:
        cur.execute("UPDATE app_login_codes SET used_at = NULL, purpose = %s "
                    "WHERE code_hash = %s AND purpose = 'link'", (LINK_RETRY, _hash(code)))
    conn.commit()


def exchange(conn, code: str, verifier: str, device: str = "") -> tuple[int, str, datetime] | None:
    """(user_id, token, expires_at) for a live login code and the matching
    verifier, else None."""
    user_id = redeem(conn, code, verifier, "login")
    if user_id is None or not enabled(user_id):
        return None
    token, expires = issue_token(conn, user_id, device)
    return user_id, token, expires


def issue_token(conn, user_id: int, device: str = "") -> tuple[str, datetime]:
    """A new 90-day sliding Bearer token for ``user_id``."""
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=TOKEN_DAYS)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO app_tokens (token_hash, user_id, device, expires_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (_hash(token), user_id, (device or "").strip()[:DEVICE_MAX] or None, expires))
    conn.commit()
    return token, expires


def user_for_token(conn, token: str) -> dict | None:
    """The Telegram user behind a live Bearer token (sliding expiry), else None."""
    if not _TOKEN_RE.match(token or ""):
        return None
    with conn.cursor() as cur:
        # first_name lives in `users`, not in user_profiles: without it the app's
        # `me` had no name on iPhone and fell back to its demo name.
        cur.execute("SELECT t.user_id, t.last_used_at, COALESCE(u.first_name, '') "
                    "FROM app_tokens t LEFT JOIN users u ON u.user_id = t.user_id "
                    "WHERE t.token_hash = %s AND t.revoked_at IS NULL AND t.expires_at > now()",
                    (_hash(token),))
        row = cur.fetchone()
    if not row:
        conn.rollback()
        return None
    user_id, last_used = int(row[0]), row[1]
    first_name = (row[2] if len(row) > 2 else "") or ""
    now = datetime.now(timezone.utc)
    if last_used is None or now - last_used > TOUCH_EVERY:
        with conn.cursor() as cur:
            cur.execute("UPDATE app_tokens SET last_used_at = now(), expires_at = %s "
                        "WHERE token_hash = %s", (now + timedelta(days=TOKEN_DAYS), _hash(token)))
    conn.commit()
    return {"id": user_id, "login_hash": _hash(token), "first_name": first_name}


def logout(conn, token: str) -> None:
    if not _TOKEN_RE.match(token or ""):
        return
    with conn.cursor() as cur:
        cur.execute("UPDATE app_tokens SET revoked_at = now() WHERE token_hash = %s "
                    "AND revoked_at IS NULL", (_hash(token),))
        cur.execute("DELETE FROM push_devices WHERE login_hash = %s", (_hash(token),))
    conn.commit()


def revoke_all(conn, user_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute("UPDATE app_tokens SET revoked_at = now() WHERE user_id = %s "
                    "AND revoked_at IS NULL", (user_id,))
        n = cur.rowcount or 0
        cur.execute("DELETE FROM app_login_codes WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM push_devices WHERE user_id = %s", (user_id,))
    conn.commit()
    return n


def allow_attempt(conn, ip: str) -> bool:
    """At most EXCHANGE_PER_MINUTE auth_exchange calls per client IP per
    minute, counted in the database (serverless instances share nothing)."""
    key = _hash("app-auth:" + (ip or "unknown"))
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO app_auth_attempts (ip_hash, attempts, window_start) VALUES (%s, 1, now())
            ON CONFLICT (ip_hash) DO UPDATE SET
                attempts = CASE WHEN app_auth_attempts.window_start < now() - INTERVAL '1 minute'
                                THEN 1 ELSE app_auth_attempts.attempts + 1 END,
                window_start = CASE WHEN app_auth_attempts.window_start < now() - INTERVAL '1 minute'
                                    THEN now() ELSE app_auth_attempts.window_start END
            RETURNING attempts
            """,
            (key,),
        )
        attempts = int(cur.fetchone()[0])
        if secrets.randbelow(50) == 0:
            cur.execute("DELETE FROM app_auth_attempts WHERE window_start < now() - INTERVAL '1 hour'")
    conn.commit()
    return attempts <= EXCHANGE_PER_MINUTE
