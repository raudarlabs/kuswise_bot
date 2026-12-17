#!/usr/bin/env bash
# Put the TEST bot's token into Vercel (Preview, branch staging).
#
# The token is read without echo, checked with getMe against the expected
# test bot, and piped straight into `vercel env add` — it is never printed
# or written to disk. Rebuild staging afterwards (env changes need a deploy).
#
# Usage: bash scripts/set_staging_bot_token.sh [expected_bot_username]
set -euo pipefail

EXPECTED="${1:-food_djini_bot}"
PROJECT=kuswise-bot
SCOPE=vicgorlenko-6241s-projects

read -r -s -p "Token of @${EXPECTED} (input hidden): " TOKEN; echo
[ -n "$TOKEN" ] || { echo "Empty token"; exit 1; }

ME=$(curl -sS "https://api.telegram.org/bot${TOKEN}/getMe" \
     | python3 -c "import json,sys; d=json.load(sys.stdin); print((d.get('result') or {}).get('username',''))")
if [ "$ME" != "$EXPECTED" ]; then
  echo "Token belongs to @${ME:-unknown}, expected @${EXPECTED}. Nothing changed."
  exit 1
fi

vercel env rm TELEGRAM_BOT_TOKEN preview staging --project "$PROJECT" --scope "$SCOPE" --yes >/dev/null 2>&1 || true
printf '%s' "$TOKEN" | vercel env add TELEGRAM_BOT_TOKEN preview staging --project "$PROJECT" --scope "$SCOPE" >/dev/null
unset TOKEN
echo "TELEGRAM_BOT_TOKEN for Preview (staging) now belongs to @${ME}."
