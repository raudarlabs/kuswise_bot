"""Premium entitlement — the single source of truth for a user's tier.

Foundation stub (2.0, see WORKSTREAMS.md): workstream D replaces the body
with the real subscriptions/payments logic. Other streams (quotas in C,
memory window in H, dashboard in J, budget mode in K) code against this
signature from day one, so they don't wait for D.

Contract (D must keep it):
    is_premium(conn, user_id) -> bool
        True while the user has an active Premium period (paid, trial,
        gift or referral), checked on every call — never only by a cron.
"""
from __future__ import annotations


def is_premium(conn, user_id: int | None) -> bool:
    """Stub: nobody is Premium until workstream D lands."""
    return False
