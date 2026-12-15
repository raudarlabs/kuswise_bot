#!/usr/bin/env python3
"""One-shot: post missed admin-channel notifications for given users.

Why this exists
---------------
The earlier finish-line backfill (commit 4978600) replicated the
user-side welcome message but never called `_notify_admin_new_user`.
Hence: those users got their "🎉 All set!" messages, but the
ADMIN_NOTIFY_CHAT_ID channel never saw their notifications.

This script takes the user ids on the command line and posts the
standard id + goal notification (`lib.privacy.admin_new_user_text`,
FIX_PLAN 3.5) for each, then stamps the
`admin_notified_at` column so re-runs are no-ops. Going forward the
column is populated by `_finalize_onboarding` on the normal happy
path, so this script is a one-time bridge.

Usage::

    .venv/bin/python scripts/backfill_admin_notifications.py --user-ids 1,2,3
    .venv/bin/python scripts/backfill_admin_notifications.py --user-ids 1,2,3 --dry-run

Reads ``TELEGRAM_BOT_TOKEN``, ``ADMIN_NOTIFY_CHAT_ID``, and
``DATABASE_URL`` from env / ``.env``.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_ROOT, ".env"))
except ImportError:
    pass

from lib.config import ADMIN_NOTIFY_CHAT_ID
from lib.database import get_conn, get_profile, update_profile
from lib.privacy import admin_new_user_text
from lib.telegram_helpers import send_message


# Target ids come from the command line (--user-ids). Real user ids and
# names are never kept in this file (FIX_PLAN 3.6): the 2026-05-27 cohort
# this script was written for is closed and lives only in git history.


def _parse_ids(raw: str) -> list[int]:
    return [int(x) for x in raw.replace(" ", "").split(",") if x]


# Inter-send delay — Telegram cap is 30 msg/s. Matches
# pacing of the morning + finish-line backfill scripts.
_SEND_DELAY_S = 0.04


def _post_one(conn, user_id: int, dry_run: bool) -> str:
    """Post the admin-channel notification for one user. Returns a
    one-line operator log string."""
    profile = get_profile(conn, user_id)
    if not profile:
        return f"! uid={user_id:>10} skipped (no profile row)"

    if profile.get("admin_notified_at"):
        return (f"⏭ uid={user_id:>10} already notified at "
                f"{profile['admin_notified_at']}")

    if dry_run:
        return f"DRY uid={user_id:>10} ({profile.get('lang')}) would post"

    if not ADMIN_NOTIFY_CHAT_ID:
        return f"! uid={user_id:>10} skipped (ADMIN_NOTIFY_CHAT_ID unset)"
    try:
        chat_id = int(ADMIN_NOTIFY_CHAT_ID)
    except (TypeError, ValueError):
        return f"! uid={user_id:>10} skipped (invalid ADMIN_NOTIFY_CHAT_ID)"

    text = admin_new_user_text(profile)
    resp = send_message(chat_id, text)
    if not (isinstance(resp, dict) and resp.get("ok")):
        return (f"⚠ uid={user_id:>10} send failed: "
                f"{str(resp)[:120]}")

    # Mark notified so re-runs are no-ops.
    update_profile(conn, user_id,
                   admin_notified_at=datetime.now(timezone.utc).isoformat())
    return f"✓ uid={user_id:>10} ({profile.get('lang')}) posted"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print what would be posted without actually sending or "
             "stamping the DB.",
    )
    parser.add_argument("--user-ids", required=True,
                        help="Comma-separated Telegram user ids.")
    args = parser.parse_args()

    conn = get_conn()
    posted = 0
    try:
        for uid in _parse_ids(args.user_ids):
            outcome = _post_one(conn, uid, dry_run=args.dry_run)
            print(outcome, flush=True)
            if outcome.startswith("✓"):
                posted += 1
                time.sleep(_SEND_DELAY_S)
        print(f"\nDone. {posted} admin notifications posted.")
    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
