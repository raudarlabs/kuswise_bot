# KusWise MCP on the isolated staging branch

Use the remote Streamable HTTP server at
`https://kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app/api/mcp`.
The preview checks the QA environment on every HTTP request. No plugin, production endpoint or write tool is installed.

## Connect a QA diary

1. In a client supporting custom remote MCP servers, choose OAuth and a pre-registered public client. There is no client secret. Choose the client ID below. Allow the client to complete its PKCE flow.
2. Open the QA Mini App from @food_djini_bot with a completed adult test profile. In Profile → Account & data → AI assistants choose the same client and approve the one-time code.
3. Enter the code only on the HTTPS KusWise QA consent page opened from your own assistant. Do not send it in chat. Confirm the one-hour access. The assistant handles the redirect.
4. Ask for the last seven days of logged nutrition. Compare one day against the QA diary and check that days with missing data stay distinct from zero intake.
5. Refresh the status in KusWise. Disconnect the service and check that the next call fails. This cannot erase data the client has already received.

|Service|Client ID|Exact callback|
|---|---|---|
|Claude|kuswise-claude|https://claude.ai/api/mcp/auth_callback|
|ChatGPT|kuswise-chatgpt|https://chatgpt.com/connector_platform_oauth_redirect|

The ChatGPT callback requires issuer identification. If a client offers a different callback, verify its OAuth configuration before making any changes. Do not use wildcard callbacks.
See [Claude custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp), [OpenAI OAuth](https://developers.openai.com/plugins/build/auth) and [MCP](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization).

## Limits

The scope `nutrition:read` is limited to the authenticated user. `kuswise_day` returns a local date with grouped meal nutrition and daily water. `kuswise_summary` returns up to 30 recent local dates, subject to the existing diary history limit. No free text, personal identifiers, photo URLs, body metrics or chat logs are returned. Pairing codes last 5 minutes, PKCE authorization codes last 90 seconds, grants last one hour with no refresh. A new pairing invalidates the previous connection for that service. Grant hashes are excluded from account exports. Account deletion and diary merges revoke access.

## Test

Run `pytest -q tests/test_mcp.py`. To include the integration case, set `MCP_TEST_DSN` to a disposable PostgreSQL Unix socket database. It creates and removes its own random schema. Optionally point `MCP_SDK_PYTHON` at a separate environment with the official Python SDK (tested with mcp 1.30.0). The SDK runs against localhost with synthetic data. These checks do not confirm either provider's live user interface.
