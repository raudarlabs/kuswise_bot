"""Sign in with Apple for the iPhone app, with or without Telegram.

Contract: the app session's apple-login-contract.md (19.12.2026). Behind
the ``apple_login`` flag.

* ``verify_identity_token``: the JWT Apple gave the app. RS256 against
  Apple's JWKS (cached; fetched again for an unknown ``kid``), ``iss``,
  ``aud`` (``APPLE_BUNDLE_IDS``), ``exp`` and ``nonce`` = sha256 hex of the
  raw nonce the app sends. The RSA check is plain PKCS#1 v1.5 with SHA-256
  on Python integers (no new dependency): the whole encoded block must
  match exactly, so no loose parsing can be fooled.
* ``sign_in``: a known ``sub`` logs in to its account; a new one gets an
  app-only account (lib/identity.py: synthetic id below -2**52, default
  targets, ``onboarding_step = 'app'`` until the app's own onboarding has
  sex, age, height, weight and goal).
* ``link`` / ``unlink``: an Apple ID on a Telegram account.
* ``join_telegram``: an app-only account joins a Telegram account (code
  from /start ak_…). When the Telegram side has no meals the app account's
  data moves onto it; when both have meals the caller must choose: join both
  diaries (lib/account_merge.py) or keep one, and the other one is deleted
  as /delete does.

Apple's refresh token (for the revoke at account deletion) needs the
owner's .p8 key and an ES256 signer; until then ``authorization_code`` is
ignored and nothing is stored (TestFlight does not need it).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from typing import Callable

from lib.identity import APP_ONLY_MAX, is_app_only
from lib.log import error

FLAG = "apple_login"
ISSUER = "https://appleid.apple.com"
JWKS_URL = "https://appleid.apple.com/auth/keys"
DEFAULT_BUNDLE_IDS = ("app.kuswise.ios",)
CLOCK_SKEW_S = 120
JWKS_TTL_S = 6 * 3600
JWKS_REFETCH_MIN_S = 60
TOKEN_MAX_CHARS = 3500
FIRST_NAME_MAX = 64
_NONCE_RE = re.compile(r"^[A-Za-z0-9._~-]{16,128}$")
# DER prefix of DigestInfo for SHA-256 (RFC 8017, 9.2 note 1).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")

_jwks: dict = {"keys": {}, "at": 0.0}


# ------------------------------------------------------------------ flag --

def mode() -> str:
    from lib import flags
    return flags.mode(FLAG)


def enabled_for(user_id: int | None) -> bool:
    """For a known account the usual per-user flag; before an account exists
    only ``on`` lets a new person in."""
    from lib import flags
    if user_id is None:
        return mode() == "on"
    return flags.is_enabled(FLAG, user_id)


def bundle_ids() -> tuple[str, ...]:
    raw = os.environ.get("APPLE_BUNDLE_IDS") or ""
    ids = tuple(x.strip() for x in raw.split(",") if x.strip())
    return ids or DEFAULT_BUNDLE_IDS


# ------------------------------------------------------------------ JWT --

def _b64url(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _int(part: str) -> int:
    return int.from_bytes(_b64url(part), "big")


def rsa_verify_sha256(n: int, e: int, message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256. Keys under 2048 bits are refused."""
    k = (n.bit_length() + 7) // 8
    if k < 256 or len(signature) != k or e < 3:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    digest = hashlib.sha256(message).digest()
    pad = k - 3 - len(_SHA256_DIGEST_INFO) - len(digest)
    if pad < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * pad + b"\x00" + _SHA256_DIGEST_INFO + digest
    return hmac.compare_digest(em, expected)


def _fetch_jwks() -> dict[str, tuple[int, int]]:
    import httpx
    resp = httpx.get(JWKS_URL, timeout=5)
    resp.raise_for_status()
    keys = {}
    for k in (resp.json() or {}).get("keys") or []:
        if k.get("kty") == "RSA" and k.get("kid") and k.get("n") and k.get("e"):
            keys[str(k["kid"])] = (_int(k["n"]), _int(k["e"]))
    return keys


def apple_key(kid: str) -> tuple[int, int] | None:
    """Apple's public key ``kid`` (n, e), from the cache or a fresh fetch."""
    now = time.monotonic()
    fresh = now - _jwks["at"] < JWKS_TTL_S
    if kid not in _jwks["keys"] or not fresh:
        if now - _jwks["at"] >= JWKS_REFETCH_MIN_S or not _jwks["keys"]:
            try:
                _jwks["keys"] = _fetch_jwks()
                _jwks["at"] = now
            except Exception as exc:
                error("apple_jwks_failed", exc=exc)
    return _jwks["keys"].get(kid)


def nonce_hash(raw_nonce: str) -> str:
    return hashlib.sha256(raw_nonce.encode("utf-8")).hexdigest()


def verify_identity_token(token: str, raw_nonce: str, *, now: float | None = None,
                          key_lookup: Callable[[str], tuple[int, int] | None] | None = None) -> dict | None:
    """The checked claims ``{sub, email}`` of an Apple identity token, or
    None for anything wrong."""
    if not isinstance(token, str) or not isinstance(raw_nonce, str):
        return None
    if len(token) > TOKEN_MAX_CHARS or not _NONCE_RE.match(raw_nonce):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        header = json.loads(_b64url(parts[0]))
        claims = json.loads(_b64url(parts[1]))
        signature = _b64url(parts[2])
    except Exception:
        return None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return None
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        return None
    key = (key_lookup or apple_key)(header["kid"])
    if not key or not rsa_verify_sha256(key[0], key[1], f"{parts[0]}.{parts[1]}".encode("ascii"), signature):
        return None
    now = time.time() if now is None else now
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if claims.get("iss") != ISSUER or not any(a in bundle_ids() for a in auds if isinstance(a, str)):
        return None
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or exp < now - CLOCK_SKEW_S:
        return None
    if isinstance(iat, (int, float)) and iat > now + CLOCK_SKEW_S:
        return None
    if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"], nonce_hash(raw_nonce)):
        return None
    sub = claims.get("sub")
    if not isinstance(sub, str) or not 1 <= len(sub) <= 255:
        return None
    email = claims.get("email")
    return {"sub": sub, "email": email[:254] if isinstance(email, str) else None}


# ------------------------------------------------------------- accounts --

def user_for_sub(conn, sub: str) -> int | None:
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM apple_identities WHERE sub = %s", (sub,))
        row = cur.fetchone()
    return int(row[0]) if row else None


def sub_of(conn, user_id: int) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT sub FROM apple_identities WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return str(row[0]) if row else None


def clean_name(value) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:FIRST_NAME_MAX]


def create_app_only(conn, claims: dict, first_name: str, lang: str, tz: str | None) -> int:
    """A new account with no Telegram, default targets and the app's
    onboarding still to do."""
    from lib.database import ensure_profile_row, update_profile, upsert_user
    with conn.cursor() as cur:
        cur.execute("SELECT nextval('app_only_user_seq')")
        n = int(cur.fetchone()[0])
    user_id = APP_ONLY_MAX - n
    upsert_user(conn, user_id, None, first_name, "apple")
    ensure_profile_row(conn, user_id)
    update_profile(conn, user_id, onboarding_step="app", lang=lang, tz=tz or "Europe/Kyiv",
                   daily_calorie_target=2000, recommended_calorie_target=2000)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO apple_identities (sub, user_id, email) VALUES (%s, %s, %s)",
                    (claims["sub"], user_id, claims.get("email")))
    conn.commit()
    return user_id


def sign_in(conn, claims: dict, first_name: str = "", lang: str = "uk",
            tz: str | None = None) -> tuple[int, bool]:
    """(user_id, created). The name Apple gives once fills an empty one."""
    user_id = user_for_sub(conn, claims["sub"])
    if user_id is None:
        return create_app_only(conn, claims, first_name, lang, tz), True
    if first_name:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET first_name = %s WHERE user_id = %s "
                        "AND COALESCE(first_name, '') = ''", (first_name, user_id))
        conn.commit()
    return user_id, False


def meal_stats(conn, user_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM meals WHERE user_id = %s", (user_id,))
        n, first, last = cur.fetchone() or (0, None, None)
    return {"meals": int(n or 0), "first": first, "last": last}


def link(conn, user_id: int, claims: dict, keep: str | None = None, seen: int | None = None) -> str:
    """Tie this Apple ID to a Telegram account. ``ok`` | ``conflict`` (the
    Apple ID already has its own app-only account with meals; ``keep='both'``
    joins that diary to this one, ``keep='telegram'`` deletes it, but only
    when it still has the ``seen`` number of meals the person was shown) | ``taken`` (it belongs to another Telegram
    account). An empty app-only account of that Apple ID is removed and the
    ID moves here."""
    owner = user_for_sub(conn, claims["sub"])
    if owner == user_id:
        return "ok"
    if owner is not None:
        if not is_app_only(owner):
            return "taken"
        meals = meal_stats(conn, owner)["meals"]
        if meals > 0:
            if keep == "both":
                _move(conn, owner, user_id, replace_identity=claims["sub"], both=True)
            elif keep == "telegram" and seen == meals:
                _move(conn, owner, user_id, keep_telegram=True, replace_identity=claims["sub"], drop=meals)
            else:
                return "conflict"
            return "ok"
        _move(conn, owner, user_id, keep_telegram=True, replace_identity=claims["sub"])
        return "ok"
    with conn.cursor() as cur:
        cur.execute("DELETE FROM apple_identities WHERE user_id = %s", (user_id,))
        cur.execute("INSERT INTO apple_identities (sub, user_id, email) VALUES (%s, %s, %s)",
                    (claims["sub"], user_id, claims.get("email")))
    conn.commit()
    return "ok"


def unlink(conn, user_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM apple_identities WHERE user_id = %s", (user_id,))
        n = cur.rowcount or 0
    conn.commit()
    return n > 0


# Sessions and devices belong to a login, not to the diary: never moved.
_SESSION_TABLES = ("mcp_grants", "app_tokens", "app_login_codes", "push_devices")


def _data_tables() -> list[str]:
    from lib import privacy
    return [t for t, col in list(privacy.HEALTH_TABLES.items()) + list(privacy.USER_TABLES.items())
            if col == "user_id" and t not in _SESSION_TABLES and t != "apple_identities"]


def _transfer_rights(cur, src, dst):
    # A single trial / launch award survives. Preserve the later end without
    # stacking two free periods. All independent grants retain their dates.
    cur.execute("""
        UPDATE billing_grants d SET starts_at=LEAST(d.starts_at,s.starts_at),
          ends_at=GREATEST(d.ends_at,s.ends_at), revoked_at=NULL
        FROM billing_grants s WHERE d.user_id=%s AND s.user_id=%s
        AND s.source=d.source AND s.source IN ('trial','gift_launch')
        AND s.revoked_at IS NULL AND (d.revoked_at IS NOT NULL OR s.ends_at>d.ends_at)
    """, (dst, src))
    cur.execute("""
        DELETE FROM billing_grants s USING billing_grants d
        WHERE d.user_id=%s AND s.user_id=%s AND s.source=d.source
          AND s.source IN ('trial','gift_launch')
    """, (dst, src))
    for table in ("billing_payments", "billing_subscriptions", "billing_grants",
                  "apple_purchase_accounts", "apple_transactions"):
        cur.execute(f"UPDATE {table} SET user_id=%s WHERE user_id=%s", (dst, src))


def _move(conn, src: int, dst: int, keep_telegram=False, replace_identity=None, both=False,
          drop=0) -> None:
    """Replace ``dst``'s diary with ``src``'s (one transaction): ``dst``
    keeps its Telegram ``users`` row and its sessions; ``src`` is gone.
    An unfinished app profile does not replace the Telegram one.
    ``both``: ``src``'s records are added to ``dst``'s instead.
    ``drop``: how many meals of ``src`` the person agreed to delete."""
    from lib import account_merge, privacy
    from lib.database import get_profile
    keep_dst_profile = (get_profile(conn, src) or {}).get("onboarding_step") != "done"
    try:
        with conn.cursor() as cur:
            for uid in sorted([src, dst]):
                cur.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (uid,))
            cur.execute("SELECT sub FROM apple_identities WHERE user_id=%s FOR UPDATE", (src,))
            identity = cur.fetchone()
            if not identity or (replace_identity and identity[0] != replace_identity):
                raise ValueError("Account already joined")
            if replace_identity:
                cur.execute("SELECT COUNT(*) FROM meals WHERE user_id=%s", (src,))
                if not both and cur.fetchone()[0] != drop:
                    raise ValueError("Apple diary has changed")
                cur.execute("DELETE FROM apple_identities WHERE user_id=%s", (dst,))
            cur.execute("DELETE FROM mcp_grants WHERE user_id IN (%s,%s)", (src, dst))
            _transfer_rights(cur, src, dst)
            if both:
                account_merge.merge(cur, src, dst)
            for table in _data_tables():
                if not privacy._table_exists(cur, table):
                    continue
                if keep_telegram or both:
                    cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (src,))
                    continue
                if table == "user_profiles" and keep_dst_profile:
                    cur.execute("DELETE FROM user_profiles WHERE user_id = %s", (src,))
                    continue
                cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (dst,))
                cur.execute(f"UPDATE {table} SET user_id = %s WHERE user_id = %s", (dst, src))
            for table in _SESSION_TABLES:
                cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (src,))
            cur.execute("UPDATE apple_identities SET user_id = %s WHERE user_id = %s", (dst, src))
            cur.execute("DELETE FROM users WHERE user_id = %s", (src,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def join_telegram(conn, app_user: int, tg_user: int, keep: str | None) -> tuple[str, dict]:
    """Join app-only ``app_user`` to Telegram ``tg_user``. Returns
    (``moved``, {}) or (``conflict``, {apple, telegram}) when both have
    meals and ``keep`` is not ``both`` / ``apple`` / ``telegram``; (``refused``, {})
    when the call makes no sense (not app-only, Telegram side already has
    another Apple ID)."""
    if not is_app_only(app_user) or is_app_only(tg_user) or app_user == tg_user:
        return "refused", {}
    sub = sub_of(conn, app_user)
    other = sub_of(conn, tg_user)
    if sub is None or (other is not None and other != sub):
        return "refused", {}
    a, t = meal_stats(conn, app_user), meal_stats(conn, tg_user)
    if a["meals"] and t["meals"] and keep not in ("both", "apple", "telegram"):
        return "conflict", {"apple": a, "telegram": t}
    if keep == "both" and a["meals"] and t["meals"]:
        _move(conn, app_user, tg_user, both=True)
    else:
        _move(conn, app_user, tg_user, keep_telegram=keep == "telegram" and bool(t["meals"]))
    return "moved", {}
