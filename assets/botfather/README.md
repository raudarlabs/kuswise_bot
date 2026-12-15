# BotFather texts (RELEASE_2_0_PLAN 3.10)

Prepared by stream E, **not applied**. Changing the live bot's description is
an owner action (WORKSTREAMS.md rule 8).

| File | Bot API method / BotFather command | Limit |
|---|---|---|
| `description_uk.txt`, `description_en.txt` | `setMyDescription` / `/setdescription` — shown in an empty chat before /start | 512 chars |
| `short_description_uk.txt`, `short_description_en.txt` | `setMyShortDescription` / `/setabouttext` — profile "About" and share card | 120 chars |

Language: Ukrainian is the default (no `language_code`), English goes with
`language_code=en`. Strip the trailing newline when sending.
`tests/test_stream_e.py` checks the limits.

Applying with the Bot API (owner, test bot first):

```bash
TOKEN=...   # the bot's token
curl -sS "https://api.telegram.org/bot$TOKEN/setMyDescription" \
  --data-urlencode "description@description_uk.txt"
curl -sS "https://api.telegram.org/bot$TOKEN/setMyDescription" \
  --data-urlencode "description@description_en.txt" -d language_code=en
curl -sS "https://api.telegram.org/bot$TOKEN/setMyShortDescription" \
  --data-urlencode "short_description@short_description_uk.txt"
curl -sS "https://api.telegram.org/bot$TOKEN/setMyShortDescription" \
  --data-urlencode "short_description@short_description_en.txt" -d language_code=en
```

The command menu (8 commands) is set per chat by the bot itself for
`diary_v2` users; the bot-wide default menu switches when `diary_v2=on`
and `scripts/setup_bot_commands.py` is re-run.
