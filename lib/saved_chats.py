"""User-initiated snapshots of the active /ask conversation, separate from its 1h TTL."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone


def saved(conn, uid, item_id=None):
    with conn.cursor() as cur:
        if item_id is not None:
            cur.execute("SELECT messages FROM saved_chats WHERE user_id=%s AND id=%s", (uid, item_id))
            row = cur.fetchone()
            return row[0] if row else None
        cur.execute("""SELECT id, title, created_at FROM saved_chats WHERE user_id=%s
                       ORDER BY id DESC""", (uid,))
        return [{"id": i, "title": title, "created_at": at.isoformat()} for i, title, at in cur.fetchall()]


def remove(conn, uid, item_id):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM saved_chats WHERE user_id=%s AND id=%s", (uid, item_id))
    conn.commit()


def switch(conn, uid, limit, restore_id=None):
    """Archive and start fresh, or reopen an archive after saving the current conversation.
    Lock only the rows we replace. A concurrent new turn must not be deleted.
    """
    now = datetime.now(timezone.utc)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (uid,))
            messages = saved(conn, uid, restore_id) if restore_id else []
            if messages is None:
                conn.rollback()
                return None
            cur.execute("""SELECT id, role, content FROM chat_sessions
                           WHERE user_id=%s AND created_at >= %s
                           ORDER BY id DESC FOR UPDATE""",
                        (uid, (now - timedelta(hours=1)).isoformat()))
            rows = cur.fetchall()
            current = [{"role": role, "text": text} for _, role, text in reversed(rows[:limit])
                       if role in ("user", "assistant")]
            if not current and not restore_id:
                conn.rollback()
                return None
            if current and current != messages:
                title = next((m["text"] for m in current if m["role"] == "user"), current[0]["text"])
                cur.execute("""INSERT INTO saved_chats (user_id,title,messages)
                               SELECT %s,%s,%s::jsonb WHERE NOT EXISTS
                               (SELECT 1 FROM saved_chats WHERE user_id=%s AND title=%s AND messages=%s::jsonb)""",
                            (uid, title[:100], json.dumps(current), uid, title[:100], json.dumps(current)))
            if rows:
                cur.execute("DELETE FROM chat_sessions WHERE user_id=%s AND id=ANY(%s)",
                            (uid, [r[0] for r in rows]))
            for m in messages:
                cur.execute("INSERT INTO chat_sessions(user_id,role,content,created_at) VALUES(%s,%s,%s,%s)",
                            (uid, m["role"], m["text"], now.isoformat()))
        conn.commit()
        return messages
    except Exception:
        conn.rollback()
        raise
