"""Staging only. Exchange a provider-specific pairing secret for PKCE, then a short read grant."""

from __future__ import annotations

import hashlib
import re
import secrets

from lib import age_policy, app_auth, stage_qa

ISSUER = "https://" + stage_qa.HOST
RESOURCE = ISSUER + "/api/mcp"
SCOPE = "nutrition:read"
CLIENTS = {
    "kuswise-claude": ("Claude", "https://claude.ai/api/mcp/auth_callback"),
    "kuswise-chatgpt": (
        "ChatGPT",
        "https://chatgpt.com/connector_platform_oauth_redirect",
    ),
}
PROTECTED = {
    "resource": RESOURCE,
    "authorization_servers": [ISSUER],
    "scopes_supported": [SCOPE],
    "bearer_methods_supported": ["header"],
}
METADATA = {
    "issuer": ISSUER,
    "authorization_endpoint": RESOURCE + "?op=authorize",
    "token_endpoint": RESOURCE + "?op=token",
    "revocation_endpoint": RESOURCE + "?op=revoke",
    "response_types_supported": ["code"],
    "grant_types_supported": ["authorization_code"],
    "authorization_response_iss_parameter_supported": True,
    "code_challenge_methods_supported": ["S256"],
    "token_endpoint_auth_methods_supported": ["none"],
    "scopes_supported": [SCOPE],
}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def eligible(profile):
    age = (profile or {}).get("age")
    return (
        stage_qa.active()
        and age_policy.valid(age)
        and age >= 18
        and profile.get("onboarding_step") == "done"
    )


def manage(ctx, body):
    if not stage_qa.active():
        return 403, {"ok": False, "error": "unavailable"}
    client = body.get("client_id")
    op = body.get("operation")
    if op not in ("status", "pair", "disconnect") or (
        op != "status" and (not isinstance(client, str) or client not in CLIENTS)
    ):
        return 400, {"ok": False, "error": "bad_request"}
    data = {"ok": True}
    with ctx.conn.cursor() as cur:
        if op == "pair":
            if not eligible(ctx.profile) or body.get("consent") is not True:
                return 403, {"ok": False, "error": "unavailable"}
            secret = secrets.token_hex(10)
            cur.execute(
                """
                INSERT INTO mcp_grants (user_id,client_id,phase,secret_hash,expires_at)
                VALUES (%s,%s,'pair',%s,now()+interval '5 minutes')
                ON CONFLICT (user_id,client_id) DO UPDATE SET phase='pair',
                  secret_hash=excluded.secret_hash, challenge=NULL, expires_at=excluded.expires_at
            """,
                (ctx.user_id, client, digest(secret)),
            )
            data["pairing_code"] = secret
        elif op == "disconnect":
            cur.execute(
                "DELETE FROM mcp_grants WHERE user_id=%s AND client_id=%s",
                (ctx.user_id, client),
            )
        cur.execute(
            "SELECT client_id, phase FROM mcp_grants WHERE user_id=%s AND expires_at>now()",
            (ctx.user_id,),
        )
        data["connections"] = dict(cur.fetchall())
    ctx.conn.commit()
    return 200, data


def client_valid(params):
    client = CLIENTS.get(params.get("client_id"))
    return (
        client
        and params.get("redirect_uri") == client[1]
        and params.get("resource", RESOURCE) == RESOURCE
        and params.get("scope", SCOPE) == SCOPE
    )


def authorization_valid(params):
    return (
        client_valid(params)
        and params.get("response_type") == "code"
        and params.get("code_challenge_method") == "S256"
        and re.fullmatch(r"[A-Za-z0-9_-]{43}", params.get("code_challenge", ""))
        and 0 < len(params.get("state", "")) <= 1024
    )


def approve(conn, params, pairing):
    if not authorization_valid(params) or not re.fullmatch("[a-f0-9]{20}", pairing):
        return None
    code = secrets.token_urlsafe(32)
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE mcp_grants SET phase='code',secret_hash=%s,challenge=%s,
                expires_at=now()+interval '90 seconds'
            WHERE phase='pair' AND secret_hash=%s AND client_id=%s AND expires_at>now()
            RETURNING 1
        """,
            (
                digest(code),
                params["code_challenge"],
                digest(pairing),
                params["client_id"],
            ),
        )
        ok = cur.fetchone()
    conn.commit()
    return code if ok else None


def exchange(conn, params):
    verifier = params.get("code_verifier", "")
    if (
        not client_valid(params)
        or params.get("grant_type") != "authorization_code"
        or not re.fullmatch("[A-Za-z0-9._~-]{43,128}", verifier)
    ):
        return None
    token = "kwm_" + secrets.token_urlsafe(32)
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE mcp_grants SET phase='access',secret_hash=%s,challenge=NULL,
              expires_at=now()+interval '1 hour'
            WHERE phase='code' AND secret_hash=%s AND client_id=%s
              AND challenge=%s AND expires_at>now() RETURNING 1
        """,
            (
                digest(token),
                digest(params.get("code", "")),
                params["client_id"],
                app_auth.challenge_of(verifier),
            ),
        )
        ok = cur.fetchone()
    conn.commit()
    if ok:
        return {
            "access_token": token,
            "token_type": "Bearer",
            "scope": SCOPE,
            "expires_in": 3600,
        }
    return None


def owner(conn, token):
    if not re.fullmatch(r"kwm_[A-Za-z0-9_-]{43}", token):
        return None
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.user_id,p.tz FROM mcp_grants g JOIN user_profiles p USING(user_id)
            WHERE g.secret_hash=%s AND g.phase='access' AND g.expires_at>now()
              AND p.age BETWEEN 18 AND %s AND p.onboarding_step='done'
            FOR SHARE OF g,p
        """,
            (digest(token), age_policy.MAX_AGE),
        )
        return cur.fetchone()
