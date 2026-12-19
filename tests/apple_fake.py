"""A throwaway RSA key and Apple-like identity tokens for tests (pure
Python: the bot has no crypto dependency)."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time

_SMALL = [p for p in range(3, 2000, 2) if all(p % q for q in range(3, int(p ** 0.5) + 1, 2))]


def _probable_prime(n: int, rounds: int = 24) -> bool:
    if any(n % p == 0 for p in _SMALL):
        return n in _SMALL
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int) -> int:
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _probable_prime(c):
            return c


_KEY: dict = {}


def key(bits: int = 2048) -> tuple[int, int, int]:
    """(n, e, d), made once per process."""
    if bits not in _KEY:
        e = 65537
        while True:
            p, q = _prime(bits // 2), _prime(bits // 2)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e:
                break
        _KEY[bits] = (p * q, e, pow(e, -1, phi))
    return _KEY[bits]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def sign(n: int, d: int, message: bytes) -> bytes:
    k = (n.bit_length() + 7) // 8
    info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (k - 3 - len(info)) + b"\x00" + info
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def token(sub: str, raw_nonce: str, *, aud: str = "app.kuswise.ios", kid: str = "test",
          exp_in: int = 600, iss: str = "https://appleid.apple.com", alg: str = "RS256",
          email: str | None = "x@privaterelay.appleid.com", bits: int = 2048) -> str:
    n, _e, d = key(bits)
    header = _b64(json.dumps({"alg": alg, "kid": kid}).encode())
    claims = {"iss": iss, "aud": aud, "sub": sub, "exp": int(time.time()) + exp_in, "iat": int(time.time()),
              "nonce": hashlib.sha256(raw_nonce.encode()).hexdigest()}
    if email:
        claims["email"] = email
    payload = _b64(json.dumps(claims).encode())
    return f"{header}.{payload}.{_b64(sign(n, d, f'{header}.{payload}'.encode()))}"


def lookup(kid: str):
    n, e, _d = key()
    return (n, e) if kid == "test" else None
