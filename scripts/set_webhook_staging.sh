#!/usr/bin/env bash
# Register the TEST bot's webhook on the staging preview (RELEASE_2_0_INTEGRATION.md).
#
# Reads WEBHOOK_SECRET and VERCEL_URL from .env.staging.local (git-ignored),
# asks for the test bot token without echoing it, and refuses to continue
# unless Telegram says the token belongs to the expected test bot — so the
# production bot (whose token sits in .env) can never be pointed at staging.
#
# Usage: bash scripts/set_webhook_staging.sh [expected_bot_username]
set -euo pipefail
cd "$(dirname "$0")/.."

EXPECTED="${1:-food_djini_bot}"
[ -f .env.staging.local ] || { echo "No .env.staging.local (WEBHOOK_SECRET, VERCEL_URL)"; exit 1; }
set -a; . ./.env.staging.local; set +a

read -r -s -p "Token of @${EXPECTED} (input hidden): " TELEGRAM_BOT_TOKEN; echo
[ -n "$TELEGRAM_BOT_TOKEN" ] || { echo "Empty token"; exit 1; }
export TELEGRAM_BOT_TOKEN

ME=$(curl -sS "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getMe" \
     | python3 -c "import json,sys; d=json.load(sys.stdin); print((d.get('result') or {}).get('username',''))")
if [ "$ME" != "$EXPECTED" ]; then
  echo "Token belongs to @${ME:-unknown}, expected @${EXPECTED}. Nothing changed."
  exit 1
fi
echo "Token is @${ME}. Webhook -> https://${VERCEL_URL}/api/webhook"
.venv/bin/python scripts/set_webhook.py
