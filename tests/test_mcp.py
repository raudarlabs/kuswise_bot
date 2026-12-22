"""Offline checks. PostgreSQL case requires a disposable local Unix socket."""

from __future__ import annotations

import os
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from api import mcp
from lib import app_api, app_auth, database, mcp_auth as auth, mcp_tools, stage_qa

CLIENT = "kuswise-claude"
SECOND = "kuswise-chatgpt"
VERIFIER = "a" * 50


def params(client=CLIENT):
    return dict(
        client_id=client,
        redirect_uri=auth.CLIENTS[client][1],
        response_type="code",
        code_challenge_method="S256",
        code_challenge=app_auth.challenge_of(VERIFIER),
        scope=auth.SCOPE,
        resource=auth.RESOURCE,
        state='opaque"&test',
    )


@pytest.mark.parametrize(
    "invalid",
    [
        {"client_id": "other"},
        {"redirect_uri": "https://example.org/"},
        {"resource": "https://example.org/"},
        {"scope": "nutrition:write"},
        {"code_challenge_method": "plain"},
        {"code_challenge": ""},
        {"state": ""},
    ],
)
def test_authorize(invalid):
    assert auth.authorization_valid(params())
    assert not auth.authorization_valid({**params(), **invalid})
    assert "opaque&quot;&amp;test" in mcp.consent(params())
    with pytest.raises(ValueError):
        mcp.fields("state=A&state=B")


def test_policy(monkeypatch):
    profile = {"age": 20, "onboarding_step": "done"}
    monkeypatch.setattr(stage_qa, "active", lambda: False)
    assert not auth.eligible(profile)
    monkeypatch.setattr(stage_qa, "active", lambda: True)
    assert auth.eligible(profile)
    for age in (None, 17, True, 101):
        assert not auth.eligible({**profile, "age": age})
    assert not auth.eligible({**profile, "onboarding_step": "start"})
    assert auth.owner(None, "app-session") is None
    assert all(t["annotations"]["readOnlyHint"] for t in mcp_tools.TOOLS)


def test_no_identity_arguments():
    for name, arg in [
        ("kuswise_day", {"user_id": 22}),
        ("kuswise_summary", {"days": 31}),
        ("kuswise_summary", {"days": True}),
        ("write", {}),
    ]:
        response = mcp_tools.rpc(
            None,
            (1, "Europe/Kyiv"),
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "tools/call",
                "params": {"name": name, "arguments": arg},
            },
        )
        assert response["error"]["code"] == -32602


@pytest.fixture
def pg(monkeypatch):
    dsn = os.getenv("MCP_TEST_DSN")
    if not dsn:
        pytest.skip("Provide a disposable local MCP_TEST_DSN")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    from uuid import uuid4

    info = conninfo_to_dict(dsn)
    if (
        not info.get("host", "").startswith("/")
        or info.get("hostaddr")
        or info.get("service")
    ):
        pytest.fail("Only local socket databases allowed")
    schema = "test_" + uuid4().hex

    def connect():
        return psycopg.connect(dsn, options="-c search_path=" + schema)

    monkeypatch.setattr(database, "get_conn", connect)
    monkeypatch.setattr(database, "_SCHEMA_INITIALISED", False)
    monkeypatch.setattr(stage_qa, "active", lambda: True)
    with connect() as conn:
        conn.execute("CREATE SCHEMA " + schema)
        conn.commit()
        try:
            database.init_db(conn)
            yield conn
        finally:
            conn.rollback()
            conn.execute("DROP SCHEMA " + schema + " CASCADE")


def test_grants(pg, monkeypatch):
    from api import dashboard

    monkeypatch.setattr(dashboard, "_history_policy", lambda *a: (90, 0))
    today = date.today().isoformat()
    monkeypatch.setattr(mcp_tools, "today_str_user", lambda _: today)
    ctx = app_api.Ctx(pg, {"id": 51}, {"age": 29, "onboarding_step": "done"})
    for uid in (51, 52):
        pg.execute(
            "INSERT INTO user_profiles(user_id,age,onboarding_step) VALUES(%s,29,'done')",
            (uid,),
        )
        pg.execute(
            """INSERT INTO meals(user_id,date,calories,meal_type,description,protein_g)
                      VALUES (%s,%s,%s,'breakfast','SENSITIVE',20)""",
            (uid, today, uid * 10),
        )
    pg.commit()

    def access(client, operation, consent=True):
        return auth.manage(
            ctx, dict(operation=operation, client_id=client, consent=consent)
        )

    assert access(CLIENT, "pair", False)[0] == 403
    server = ThreadingHTTPServer(("127.0.0.1", 0), mcp.handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%s/api/mcp" % server.server_port
    try:
        with httpx.Client(trust_env=False) as c:
            assert c.post(url, json={"method": "initialize"}).status_code == 401
            assert (
                c.post(
                    url, json={}, headers={"Origin": "https://example.org"}
                ).status_code
                == 403
            )
            assert c.get(url + "?op=protected").json() == auth.PROTECTED
            assert c.get(url + "?op=issuer").json() == auth.METADATA
            for client in (CLIENT, SECOND):
                form = params(client)
                page = c.get(url, params={**form, "op": "authorize"})
                assert page.status_code == 200
                # With no-referrer a browser sends "Origin: null" from this form.
                assert page.headers["referrer-policy"] == "same-origin"
                pair = access(client, "pair")[1]["pairing_code"]
                assert not auth.approve(
                    pg, params(SECOND if client == CLIENT else CLIENT), pair
                )
                res = c.post(
                    url + "?op=authorize",
                    data={**form, "decision": "allow", "pair": pair},
                    headers={"Origin": auth.ISSUER},
                )
                assert res.status_code == 303, res.text
                assert not auth.approve(pg, form, pair)
                query = parse_qs(urlsplit(res.headers["location"]).query)
                assert query["iss"] == [auth.ISSUER] and query["state"] == [
                    form["state"]
                ]
                grant = {
                    **form,
                    "grant_type": "authorization_code",
                    "code": query["code"][0],
                    "code_verifier": VERIFIER,
                }
                assert not auth.exchange(pg, {**grant, "code_verifier": "b" * 50})
                token = c.post(url + "?op=token", data=grant).json()["access_token"]
                if os.getenv("MCP_SDK_PYTHON"):
                    import subprocess

                    subprocess.run(
                        [os.environ["MCP_SDK_PYTHON"], "scripts/check_mcp_client.py"],
                        input=url + "\n" + token,
                        text=True,
                        check=True,
                        timeout=18,
                    )
                assert not auth.exchange(pg, grant)
                headers = {"Authorization": "Bearer " + token}

                def call(name, args):
                    return c.post(
                        url,
                        headers=headers,
                        json={
                            "method": "tools/call",
                            "jsonrpc": "2.0",
                            "id": 11,
                            "params": {"name": name, "arguments": args},
                        },
                    )

                assert "SENSITIVE" not in call("kuswise_day", {}).text
                day = call("kuswise_day", {}).json()["result"]["structuredContent"][
                    "days"
                ][0]
                assert day["nutrition"]["kcal"] == 510 and day["entries"] == 1
                assert day["meals"][0]["type"] == "breakfast"
                assert (
                    "error"
                    in call(
                        "kuswise_day",
                        {"date": (date.today() + timedelta(days=1)).isoformat()},
                    ).json()
                )
                assert (
                    call("kuswise_summary", {"days": 2}).json()["result"][
                        "structuredContent"
                    ]["days"][0]["nutrition"]
                    is None
                )
            access(CLIENT, "disconnect")
            assert call("kuswise_day", {}).status_code == 200
            assert access(SECOND, "status")[1]["connections"] == {SECOND: "access"}
            pg.execute("UPDATE user_profiles SET age=17 WHERE user_id=51")
            pg.commit()
            assert call("kuswise_day", {}).status_code == 401
            pg.execute("UPDATE user_profiles SET age=29 WHERE user_id=51")
            pg.commit()
            access(SECOND, "disconnect")
            assert call("kuswise_day", {}).status_code == 401
            pair = access(CLIENT, "pair")[1]["pairing_code"]
            pg.execute("UPDATE mcp_grants SET expires_at=now()-interval '1 minute'")
            assert not auth.approve(pg, params(), pair)
    finally:
        server.shutdown()
        server.server_close()
