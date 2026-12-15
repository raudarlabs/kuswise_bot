"""Stream J — referrals (N14): "invite a friend, both get Premium days".

Flow
    1. Every user has a random invite code (``user_growth.ref_code``); the
       link is ``t.me/<bot>?start=ref_<code>``. The Mini App shows it with
       a share button; ``ref:show`` sends it in the chat.
    2. A *new* person opens the link: ``/start ref_<code>`` (webhook, stream
       J block) or the Mini App with ``startapp=ref_<code>`` (dashboard).
       ``attach`` records the code on their row as ``pending``.
    3. When the newcomer has logged food on ``MIN_ACTIVE_DAYS`` different
       days within ``QUALIFY_WINDOW_DAYS``, both get ``BONUS_DAYS`` of
       Premium via ``billing.grant_gift(source="referral")``, stacked after
       any Premium they already have. Checked when either of them opens the
       dashboard and by ``sweep`` (for a daily cron — stream B).

Anti-abuse
    * only brand-new users can be attached: no saved meals and onboarding
      not finished; one inviter per person, first one wins;
    * no self-invites; the inviter must exist and have the ``growth`` flag;
    * the reward needs real use (meals on 2+ different days), not just
      opening the bot — fake accounts have to keep a diary for days;
    * the inviter gets at most ``MAX_REWARDS_30D`` rewards per 30 days and
      ``MAX_BONUS_DAYS_TOTAL`` days in total; past that the friend still
      gets their days, the inviter does not;
    * the pending → rewarded switch is one atomic UPDATE, so two
      concurrent checks never grant twice.

The inviter is stored on the friend's row by *code*, never by user id:
after the inviter's ``/delete`` the code is gone and nothing points at them.
Everything user-visible is behind the ``growth`` flag. Telegram's own
affiliate programme is a different thing and is not switched on here.
"""
from __future__ import annotations

import html as _html
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from lib import flags
from lib.config import TELEGRAM_BOT_USERNAME
from lib.log import error, info

FLAG = "growth"
PREFIX = "ref_"
CALLBACK_PREFIX = "ref:"

BONUS_DAYS = 7                 # each side (plan N14)
MIN_ACTIVE_DAYS = 2            # friend logged food on this many local days
QUALIFY_WINDOW_DAYS = 30       # ... within this many days of joining
MAX_REWARDS_30D = 5            # inviter rewards per rolling 30 days
MAX_BONUS_DAYS_TOTAL = 90      # inviter's lifetime referral days
CODE_LEN = 8
_CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o/1/l/i

STATUS_PENDING = "pending"
STATUS_CLAIMED = "claimed"     # transient: reward being granted
STATUS_REWARDED = "rewarded"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"

_UNSET: Any = object()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Storage (table user_growth, lib/migrations/m260_user_growth.py)
# ---------------------------------------------------------------------------

_COLS = (
    "user_id", "ref_code", "referred_by_code", "ref_via", "ref_status",
    "ref_reason", "ref_joined_at", "ref_decided_at", "ref_bonus_days",
    "emoji_granted_at", "emoji_set_at", "emoji_value", "created_at",
)


class PgStore:
    def __init__(self, conn):
        self.conn = conn

    def _one(self, sql: str, args: tuple) -> tuple | None:
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchone()

    def _all(self, sql: str, args: tuple) -> list[tuple]:
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    def _exec(self, sql: str, args: tuple) -> int:
        with self.conn.cursor() as cur:
            cur.execute(sql, args)
            n = cur.rowcount
        self.conn.commit()
        return n

    def get(self, user_id: int) -> dict | None:
        row = self._one(f"SELECT {', '.join(_COLS)} FROM user_growth WHERE user_id = %s", (user_id,))
        return dict(zip(_COLS, row)) if row else None

    def ensure(self, user_id: int, now: datetime) -> None:
        self._exec("INSERT INTO user_growth (user_id, created_at) VALUES (%s, %s) "
                   "ON CONFLICT (user_id) DO NOTHING", (user_id, now))

    def set_code(self, user_id: int, code: str) -> bool:
        """Set the code if the user has none. False on a code collision."""
        try:
            return self._exec("UPDATE user_growth SET ref_code = %s "
                              "WHERE user_id = %s AND ref_code IS NULL", (code, user_id)) > 0
        except Exception:
            self.conn.rollback()  # UNIQUE violation: try another code
            return False

    def owner_of(self, code: str) -> int | None:
        row = self._one("SELECT user_id FROM user_growth WHERE ref_code = %s", (code,))
        return int(row[0]) if row else None

    def attach(self, user_id: int, code: str, via: str, now: datetime) -> bool:
        """First inviter wins: only sets a row that has no inviter yet."""
        return self._exec(
            "UPDATE user_growth SET referred_by_code = %s, ref_via = %s, "
            "ref_status = %s, ref_joined_at = %s "
            "WHERE user_id = %s AND referred_by_code IS NULL",
            (code, via, STATUS_PENDING, now, user_id)) > 0

    def claim(self, user_id: int) -> bool:
        """Atomic pending → claimed; only one caller wins."""
        return self._exec(
            "UPDATE user_growth SET ref_status = %s WHERE user_id = %s AND ref_status = %s",
            (STATUS_CLAIMED, user_id, STATUS_PENDING)) > 0

    def decide(self, user_id: int, status: str, reason: str, now: datetime,
               bonus_days: int = 0) -> None:
        self._exec(
            "UPDATE user_growth SET ref_status = %s, ref_reason = %s, "
            "ref_decided_at = %s, ref_bonus_days = %s WHERE user_id = %s",
            (status, reason[:64], now, int(bonus_days), user_id))

    def rewards_since(self, code: str, since: datetime) -> int:
        row = self._one(
            "SELECT COUNT(*) FROM user_growth WHERE referred_by_code = %s "
            "AND ref_status = %s AND ref_bonus_days > 0 AND ref_decided_at >= %s",
            (code, STATUS_REWARDED, since))
        return int(row[0] or 0) if row else 0

    def bonus_days_total(self, code: str) -> int:
        row = self._one(
            "SELECT COALESCE(SUM(ref_bonus_days), 0) FROM user_growth "
            "WHERE referred_by_code = %s", (code,))
        return int(row[0] or 0) if row else 0

    def invitee_counts(self, code: str) -> dict[str, int]:
        rows = self._all(
            "SELECT ref_status, COUNT(*) FROM user_growth WHERE referred_by_code = %s "
            "GROUP BY ref_status", (code,))
        return {str(s): int(n) for s, n in rows}

    def pending_invitees(self, code: str, limit: int = 20) -> list[int]:
        rows = self._all(
            "SELECT user_id FROM user_growth WHERE referred_by_code = %s AND ref_status = %s "
            "ORDER BY ref_joined_at LIMIT %s", (code, STATUS_PENDING, limit))
        return [int(r[0]) for r in rows]

    def pending(self, limit: int = 500) -> list[int]:
        rows = self._all(
            "SELECT user_id FROM user_growth WHERE ref_status = %s "
            "ORDER BY ref_joined_at LIMIT %s", (STATUS_PENDING, limit))
        return [int(r[0]) for r in rows]

    def active_days(self, user_id: int, since_date: str) -> int:
        row = self._one(
            "SELECT COUNT(DISTINCT date) FROM meals WHERE user_id = %s AND date >= %s",
            (user_id, since_date))
        return int(row[0] or 0) if row else 0

    def has_meals(self, user_id: int) -> bool:
        return self._one("SELECT 1 FROM meals WHERE user_id = %s LIMIT 1", (user_id,)) is not None

    def set_emoji(self, user_id: int, granted_at=_UNSET, set_at=_UNSET, value=_UNSET) -> None:
        sets, args = [], []
        for col, val in (("emoji_granted_at", granted_at), ("emoji_set_at", set_at),
                         ("emoji_value", value)):
            if val is not _UNSET:
                sets.append(f"{col} = %s")
                args.append(val)
        if sets:
            self._exec(f"UPDATE user_growth SET {', '.join(sets)} WHERE user_id = %s",
                       (*args, user_id))

    def emoji_users(self, limit: int = 500) -> list[int]:
        rows = self._all(
            "SELECT user_id FROM user_growth WHERE emoji_granted_at IS NOT NULL "
            "ORDER BY user_id LIMIT %s", (limit,))
        return [int(r[0]) for r in rows]


def store_for(conn):
    return PgStore(conn)


# ---------------------------------------------------------------------------
# Codes and links
# ---------------------------------------------------------------------------

def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(CODE_LEN))


def parse_code(param: str | None) -> str | None:
    """``ref_<code>`` (start / startapp parameter) → code, else None."""
    p = (param or "").strip()
    if not p.startswith(PREFIX):
        return None
    code = p[len(PREFIX):]
    if len(code) != CODE_LEN or any(c not in _CODE_ALPHABET for c in code):
        return None
    return code


def code_for(conn, user_id: int, now: datetime | None = None) -> str:
    """The user's invite code, created on first use."""
    store = store_for(conn)
    row = store.get(int(user_id))
    if row and row.get("ref_code"):
        return row["ref_code"]
    store.ensure(int(user_id), now or _now())
    for _ in range(5):
        if store.set_code(int(user_id), _new_code()):
            break
    row = store.get(int(user_id)) or {}
    if not row.get("ref_code"):
        raise RuntimeError("could not allocate a referral code")
    return row["ref_code"]


def invite_link(code: str) -> str:
    bot = TELEGRAM_BOT_USERNAME or "kuswise_bot"
    return f"https://t.me/{bot}?start={PREFIX}{code}"


def share_url(link: str, text: str) -> str:
    """``t.me/share/url`` — Telegram's own chat picker (openTelegramLink in
    the Mini App, a url button in chat)."""
    return "https://t.me/share/url?" + urllib.parse.urlencode({"url": link, "text": text})


# ---------------------------------------------------------------------------
# Attach a newcomer
# ---------------------------------------------------------------------------

def _is_new_user(store, user_id: int, profile: dict | None) -> bool:
    from lib.database import profile_is_complete
    if profile and profile_is_complete(profile):
        return False
    return not store.has_meals(int(user_id))


def attach(conn, user_id: int, param: str | None, profile: dict | None,
           via: str = "start", now: datetime | None = None) -> str:
    """Record that ``user_id`` came through an invite. Returns a reason code
    (``attached`` or why not); never raises."""
    code = parse_code(param)
    if not code or not user_id:
        return "no_code"
    try:
        now = now or _now()
        store = store_for(conn)
        owner = store.owner_of(code)
        if owner is None:
            return "unknown_code"
        if owner == int(user_id):
            return "self"
        if not flags.is_enabled(FLAG, owner):
            return "flag_off"
        if not _is_new_user(store, int(user_id), profile):
            return "not_new"
        store.ensure(int(user_id), now)
        row = store.get(int(user_id)) or {}
        if row.get("referred_by_code"):
            return "already"
        if not store.attach(int(user_id), code, via, now):
            return "already"
        info("referral_attached", user_id=user_id, via=via)
        return "attached"
    except Exception as exc:
        error("referral_attach_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return "error"


# ---------------------------------------------------------------------------
# Qualification and reward
# ---------------------------------------------------------------------------

def _notify(user_id: int, key: str, locale: str, **kw) -> None:
    from lib.i18n import t
    from lib.telegram_helpers import is_blocked_response, send_message
    resp = send_message(int(user_id), t(key, locale=locale, **kw))
    if is_blocked_response(resp):
        info("referral_notify_blocked", user_id=user_id)


def _locale(conn, user_id: int) -> str:
    from lib.database import get_profile
    from lib.i18n import locale_of
    try:
        return locale_of(get_profile(conn, int(user_id)) or {})
    except Exception:
        return "uk"


def check(conn, referee_id: int, now: datetime | None = None, notify: bool = True) -> str:
    """Reward a pending referral if the friend qualifies. Returns the
    outcome: ``not_pending``, ``waiting``, ``expired``, ``rewarded``,
    ``rewarded_friend_only``."""
    from lib import billing

    now = now or _now()
    store = store_for(conn)
    row = store.get(int(referee_id))
    if not row or row.get("ref_status") != STATUS_PENDING:
        return "not_pending"
    joined = row.get("ref_joined_at") or now
    if now - joined > timedelta(days=QUALIFY_WINDOW_DAYS):
        if store.claim(int(referee_id)):
            store.decide(int(referee_id), STATUS_EXPIRED, "window", now)
        return "expired"
    since = (joined - timedelta(days=1)).date().isoformat()  # local-date slack
    if store.active_days(int(referee_id), since) < MIN_ACTIVE_DAYS:
        return "waiting"
    if not store.claim(int(referee_id)):
        return "not_pending"  # another request is granting it

    code = row["referred_by_code"]
    inviter = store.owner_of(code)
    friend_until = billing.grant_gift(conn, int(referee_id), BONUS_DAYS,
                                      note="referral: invited", source=billing.GRANT_REFERRAL, now=now)
    inviter_days = 0
    reason = "ok"
    if inviter is None:
        reason = "inviter_gone"
    elif store.rewards_since(code, now - timedelta(days=30)) >= MAX_REWARDS_30D:
        reason = "cap_30d"
    elif store.bonus_days_total(code) + BONUS_DAYS > MAX_BONUS_DAYS_TOTAL:
        reason = "cap_total"
    else:
        billing.grant_gift(conn, inviter, BONUS_DAYS, note="referral: inviter",
                           source=billing.GRANT_REFERRAL, now=now)
        inviter_days = BONUS_DAYS
    store.decide(int(referee_id), STATUS_REWARDED, reason, now, bonus_days=inviter_days)
    info("referral_rewarded", referee=referee_id, reason=reason)
    if notify:
        _notify(int(referee_id), "growth_j.ref_reward_friend", _locale(conn, referee_id),
                days=BONUS_DAYS, date=(friend_until or now).date().isoformat())
        if inviter_days:
            _notify(inviter, "growth_j.ref_reward_inviter", _locale(conn, inviter), days=BONUS_DAYS)
    return "rewarded" if inviter_days else "rewarded_friend_only"


def check_for_user(conn, user_id: int, now: datetime | None = None) -> None:
    """Dashboard open: settle the user's own referral and those of the
    friends they invited. Errors are logged, never raised."""
    try:
        store = store_for(conn)
        check(conn, int(user_id), now)
        row = store.get(int(user_id)) or {}
        if row.get("ref_code"):
            for friend in store.pending_invitees(row["ref_code"]):
                check(conn, friend, now)
    except Exception as exc:
        error("referral_check_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass


def sweep(conn, now: datetime | None = None, limit: int = 500) -> dict:
    """For a daily cron (stream B owns crons): settle pending referrals."""
    counts: dict[str, int] = {}
    for uid in store_for(conn).pending(limit):
        try:
            res = check(conn, uid, now)
        except Exception as exc:
            error("referral_sweep_failed", exc=exc, user_id=uid)
            try:
                conn.rollback()
            except Exception:
                pass
            res = "error"
        counts[res] = counts.get(res, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# What the Mini App and the chat show
# ---------------------------------------------------------------------------

def summary(conn, user_id: int) -> dict:
    code = code_for(conn, int(user_id))
    counts = store_for(conn).invitee_counts(code)
    return {
        "link": invite_link(code),
        "invited": sum(counts.values()),
        "rewarded": counts.get(STATUS_REWARDED, 0),
        "pending": counts.get(STATUS_PENDING, 0),
        "bonus_days": BONUS_DAYS,
        "min_days": MIN_ACTIVE_DAYS,
    }


def invite_message(conn, user_id: int, locale: str) -> tuple[str, dict]:
    from lib.i18n import t
    s = summary(conn, int(user_id))
    text = t("growth_j.ref_invite_text", locale=locale, days=BONUS_DAYS,
             min_days=MIN_ACTIVE_DAYS, link=_html.escape(s["link"]))
    if s["invited"]:
        text += "\n\n" + t("growth_j.ref_invite_stats", locale=locale,
                           invited=s["invited"], rewarded=s["rewarded"])
    share = share_url(s["link"], t("growth_j.ref_share_text", locale=locale, days=BONUS_DAYS))
    kb = {"inline_keyboard": [[{"text": t("growth_j.ref_btn_share", locale=locale), "url": share}]]}
    return text, kb


def handle_callback(conn, cb: dict, profile: dict | None = None) -> None:
    """``ref:show`` — send the invite link with a share button. Any button
    (``/profile``, ``/premium`` — streams E, D) can carry it."""
    from lib.i18n import locale_of, t
    from lib.telegram_helpers import answer_callback_query, send_message

    uid = (cb.get("from") or {}).get("id")
    data = cb.get("data") or ""
    locale = locale_of(profile or {})
    if not uid or not flags.is_enabled(FLAG, uid):
        answer_callback_query(cb.get("id"), t("growth_j.unavailable", locale=locale))
        return
    answer_callback_query(cb.get("id"))
    if data == "ref:show":
        text, kb = invite_message(conn, uid, locale)
        send_message(uid, text, reply_markup=kb)

