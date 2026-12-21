"""Stateless JSON-RPC subset for read-only, aggregate nutrition tools."""

from __future__ import annotations

import math
from datetime import date, timedelta

from lib.database import get_water_range
from lib.datehelpers import today_str_user
from lib.mcp_auth import SCOPE

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
NUTRIENTS = ("kcal", "protein_g", "carbs_g", "fat_g")


def tool(name, description, inputs):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": inputs,
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
            "idempotentHint": True,
        },
        "securitySchemes": [{"type": "oauth2", "scopes": [SCOPE]}],
    }


TOOLS = [
    tool(
        "kuswise_day",
        "Get my logged nutrition totals by meal and water on one local date. "
        "Defaults to today. Only the last 30 days within my history access.",
        {"date": {"type": "string", "format": "date"}},
    ),
    tool(
        "kuswise_summary",
        "Get my daily logged calories, macros, entry counts and water for "
        "the last N local days including today. Missing logs do not imply zero intake.",
        {"days": {"type": "integer", "minimum": 1, "maximum": 30, "default": 7}},
    ),
]


def query(conn, owner, name, args):
    from api.dashboard import _history_policy

    uid, zone = owner
    today = date.fromisoformat(today_str_user(zone))
    if name == "kuswise_day":
        when = args.get("date", today.isoformat())
        if set(args) - {"date"} or not isinstance(when, str):
            raise ValueError
        start = end = date.fromisoformat(when)
        if when != start.isoformat():
            raise ValueError
    elif name == "kuswise_summary":
        days = args.get("days", 7)
        if set(args) - {"days"} or type(days) is not int or not 1 <= days <= 30:
            raise ValueError
        start, end = today - timedelta(days=days - 1), today
    else:
        raise ValueError
    _, locked = _history_policy(conn, uid)
    if end > today or (today - start).days >= min(30, locked or 30):
        raise ValueError
    first, last = start.isoformat(), end.isoformat()
    water = get_water_range(conn, uid, first, last)
    results = {}
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        results[day] = {
            "date": day,
            "water_ml": water.get(day),
            "entries": 0,
            "nutrition": None,
        }
        if name == "kuswise_day":
            results[day]["meals"] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT date, CASE WHEN meal_type IN ('breakfast','lunch','dinner','snack')
                              THEN meal_type ELSE 'other' END AS category,
                   count(*), sum(calories), sum(protein_g), sum(carbs_g), sum(fat_g)
              FROM meals WHERE user_id=%s AND date BETWEEN %s AND %s
             GROUP BY date, category ORDER BY date, category
        """,
            (uid, first, last),
        )
        for day, category, count, *values in cur.fetchall():
            if day not in results:
                continue
            item = results[day]
            item["entries"] += count
            totals = item["nutrition"] or dict.fromkeys(NUTRIENTS, 0)
            row = {}
            for key, value in zip(NUTRIENTS, values):
                value = value if value is not None and math.isfinite(value) else None
                row[key] = round(value, 1) if value is not None else None
                totals[key] = (
                    totals[key] + value
                    if value is not None and totals[key] is not None
                    else None
                )
            item["nutrition"] = totals
            if "meals" in item:
                item["meals"].append({"type": category, "entries": count, **row})
    for item in results.values():
        if item["nutrition"]:
            item["nutrition"] = {
                k: round(v, 1) if v is not None else None
                for k, v in item["nutrition"].items()
            }
    return {"days": list(results.values()), "missing": "null means no recorded value"}


def rpc(conn, owner, body):
    import json

    if not isinstance(body, dict):
        body = {}
    ident = body.get("id")
    if type(ident) not in (str, int):
        ident = None
    base = {"jsonrpc": "2.0", "id": ident}

    def error(code, message):
        return {**base, "error": {"code": code, "message": message}}

    method = body.get("method")
    params = body.get("params", {})
    if body.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return error(-32600, "Invalid request")
    if "id" not in body and method.startswith("notifications/"):
        return None
    if ident is None:
        return error(-32600, "Invalid request")
    if not isinstance(params, dict):
        return error(-32602, "Invalid params")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if requested in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "KusWise QA", "version": "0.1.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        if name not in [t["name"] for t in TOOLS] or not isinstance(args, dict):
            return error(-32602, "Unknown tool or invalid arguments")
        try:
            data = query(conn, owner, name, args)
        except ValueError:
            return error(
                -32602, "Use a valid local date or range within allowed history"
            )
        result = {
            "structuredContent": data,
            "content": [{"type": "text", "text": json.dumps(data)}],
            "isError": False,
        }
    else:
        return error(-32601, "Method not found")
    return {**base, "result": result}
