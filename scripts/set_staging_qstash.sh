#!/usr/bin/env bash
# Turn on exact-time reminders for the TEST bot: put the QStash settings into
# Vercel (Preview, branch staging). See lib/scheduler.py ("Environment").
#
# You need a free Upstash account with QStash opened once
# (https://console.upstash.com/qstash). The console shows QSTASH_URL and
# QSTASH_TOKEN; this script asks for the token only and finds the region.
#
# What it does:
#   1. reads the token without echo;
#   2. asks QStash for the account's signing keys with that token (this also
#      proves the token is valid for the chosen region);
#   3. stores QSTASH_TOKEN, QSTASH_URL, QSTASH_CURRENT_SIGNING_KEY,
#      QSTASH_NEXT_SIGNING_KEY and SCHEDULER_WAKE_URL for Preview (staging).
#
# Nothing secret is printed, written to disk or put on a command line (the
# token goes to curl and to `vercel env add` through stdin). Production is
# not touched. Rebuild staging afterwards: env changes need a new deploy.
#
# Usage: bash scripts/set_staging_qstash.sh
set -euo pipefail

PROJECT=kuswise-bot
SCOPE=vicgorlenko-6241s-projects
# Without SCHEDULER_WAKE_URL the scheduler would point QStash at the
# PRODUCTION host (VERCEL_PROJECT_PRODUCTION_URL): staging must name itself.
WAKE_URL="https://kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app/api/cron_scheduler"

# Pasting into a hidden prompt is unreliable in some terminals (only part of
# the text arrives), so the token is taken from the clipboard: copy it in the
# console, press Enter here. Typing or pasting it at the prompt still works.
echo "In the QStash console, click the copy icon next to QSTASH_TOKEN."
read -r -s -p "Then press Enter here (or paste the token and press Enter): " TOKEN; echo
FROM_CLIPBOARD=0
if [ ${#TOKEN} -lt 20 ] && command -v pbpaste >/dev/null; then
  TOKEN=$(pbpaste 2>/dev/null || true); FROM_CLIPBOARD=1
fi
# The console's copy button copies a whole .env block (QSTASH_URL,
# QSTASH_TOKEN, both signing keys, one per line): take the QSTASH_TOKEN line.
if printf '%s' "$TOKEN" | grep -q 'QSTASH_TOKEN'; then
  TOKEN=$(printf '%s\n' "$TOKEN" | python3 -c "
import re, sys
m = re.search(r'QSTASH_TOKEN\s*[=:]\s*[\"\']?([A-Za-z0-9=_+/.-]+)', sys.stdin.read())
print(m.group(1) if m else '')")
fi
# Or the bare value, or one line such as QSTASH_TOKEN="..." or
# export QSTASH_TOKEN='...': keep only the value.
TOKEN="${TOKEN#"${TOKEN%%[![:space:]]*}"}"; TOKEN="${TOKEN%"${TOKEN##*[![:space:]]}"}"
TOKEN="${TOKEN#export }"; TOKEN="${TOKEN#QSTASH_TOKEN=}"; TOKEN="${TOKEN#QSTASH_TOKEN: }"
TOKEN="${TOKEN#\"}"; TOKEN="${TOKEN%\"}"; TOKEN="${TOKEN#\'}"; TOKEN="${TOKEN%\'}"
[ -n "$TOKEN" ] || { echo "Empty token. Nothing changed."; exit 1; }
case "$TOKEN" in
  *[!A-Za-z0-9=_+/.-]*) echo "The token has unexpected characters. Nothing changed."; exit 1 ;;
esac

field() {  # field NAME — read JSON on stdin, print one string field or nothing
  python3 -c "
import json, sys
try:
    print((json.load(sys.stdin) or {}).get('$1') or '')
except Exception:
    print('')"
}

# Each QStash region has its own tokens and signing keys: the region where
# the token is accepted is the one to use. The token travels in a curl
# config read from stdin, never in argv.
QSTASH_URL=""; CURRENT=""; NEXT=""; REPORT=""
for BASE in "https://qstash.upstash.io" "https://qstash-us-east-1.upstash.io"; do
  RESP=$(printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" \
         | curl -sS --max-time 20 -K - -w '\n%{http_code}' "${BASE}/v2/keys" 2>&1 || true)
  CODE="${RESP##*$'\n'}"; KEYS_JSON="${RESP%$'\n'*}"
  CURRENT=$(printf '%s' "$KEYS_JSON" | field current)
  NEXT=$(printf '%s' "$KEYS_JSON" | field next)
  # QStash's own error text (never contains the token), for the diagnosis below
  REPORT="${REPORT}  ${BASE}: HTTP ${CODE} $(printf '%s' "$KEYS_JSON" | head -c 160 | tr '\n' ' ')"$'\n'
  unset RESP KEYS_JSON
  if [ -n "$CURRENT" ] && [ -n "$NEXT" ]; then QSTASH_URL="$BASE"; break; fi
done
if [ -z "$QSTASH_URL" ]; then
  echo "QStash did not accept this token (tried the EU and US regions). Nothing changed."
  echo "What QStash answered:"
  printf '%s' "$REPORT"
  # The shape of what was pasted, without its value.
  printf '%s' "$TOKEN" | python3 -c "
import base64, json, sys
t = sys.stdin.read()
print(f'  pasted: {len(t)} characters, starts with eyJ: {t.startswith(\"eyJ\")}')
try:
    d = json.loads(base64.b64decode(t + '=' * (-len(t) % 4)))
    print('  decodes to fields:', ', '.join(sorted(d)) if isinstance(d, dict) else type(d).__name__)
except Exception:
    print('  does not decode as a QStash token (base64 JSON)')"
  exit 1
fi
echo "Token accepted, region: $QSTASH_URL"
# Do not leave the token in the clipboard.
if [ "$FROM_CLIPBOARD" = 1 ] && command -v pbcopy >/dev/null; then printf '' | pbcopy; fi

put() {  # put NAME VALUE — the value goes through stdin
  vercel env rm "$1" preview staging --project "$PROJECT" --scope "$SCOPE" --yes >/dev/null 2>&1 || true
  printf '%s' "$2" | vercel env add "$1" preview staging --project "$PROJECT" --scope "$SCOPE" >/dev/null
  echo "  set $1"
}

echo "Saving to Vercel, Preview (staging):"
put QSTASH_TOKEN "$TOKEN"
put QSTASH_CURRENT_SIGNING_KEY "$CURRENT"
put QSTASH_NEXT_SIGNING_KEY "$NEXT"
put QSTASH_URL "$QSTASH_URL"
put SCHEDULER_WAKE_URL "$WAKE_URL"
unset TOKEN CURRENT NEXT

echo
echo "Done. QStash will call: $WAKE_URL"
echo "Now staging has to be rebuilt (push any commit to the staging branch)."
