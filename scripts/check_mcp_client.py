"""Optional isolated MCP SDK check, invoked by test_mcp.py with an ephemeral token via stdin."""

import asyncio
import sys

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main():
    url, token = sys.stdin.read().splitlines()
    assert url.startswith("http://127.0.0.1:")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + token}, trust_env=False
    ) as client:
        async with streamable_http_client(url, http_client=client) as (rx, tx, _):
            async with ClientSession(rx, tx) as session:
                info = await session.initialize()
                assert info.serverInfo.name == "KusWise QA"
                tools = await session.list_tools()
                assert {t.name for t in tools.tools} == {
                    "kuswise_day",
                    "kuswise_summary",
                }
                result = await session.call_tool("kuswise_summary", {"days": 2})
                assert result.structuredContent["days"][-1]["nutrition"]["kcal"] == 510
                print(info.protocolVersion, "MCP SDK passed")


if __name__ == "__main__":
    asyncio.run(main())
