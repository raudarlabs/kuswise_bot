"""Notes for a day («guests, little sleep»), written in the app's diary.

Kus reads them next to the food: in /ask (``HistoryTools`` and the memory
block), in the evening review and in the weekly one. They explain a day, they
are never food records.

A note about an illness or a symptom is health data: it is saved and read only
with health consent, and goes away when the consent is withdrawn
(``lib/privacy.py``).
"""
from __future__ import annotations

from datetime import date, timedelta

MAX_CHARS = 500
MAX_PER_DAY = 10
READ_MAX = 40            # notes returned to the assistant for one range
CONTEXT_DAYS = 7         # of notes always in front of the assistant
CONTEXT_CHARS = 200      # of one note there

# Feeling heavy or tired is everyday talk; these name a complaint.
_COMPLAINTS = {"bloat", "heartburn", "nausea", "pain", "stool"}


def clean(text) -> str:
    """Line breaks stay, other runs of spaces do not."""
    lines = [" ".join(x.split()) for x in str(text or "").replace("\x00", "").splitlines()]
    return "\n".join(x for x in lines if x)


def is_health(text: str) -> bool:
    from lib import memory, wellbeing
    return memory.is_health_fact(text) or wellbeing.is_red_flag(text) or wellbeing.classify(text) in _COMPLAINTS


def add(conn, user_id: int, day: str, text: str) -> int | None:
    """The new note's id, or None when the day has ``MAX_PER_DAY`` already."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (int(user_id),))
        cur.execute("SELECT COUNT(*) FROM day_notes WHERE user_id = %s AND day = %s", (user_id, day))
        if int(cur.fetchone()[0]) >= MAX_PER_DAY:
            conn.commit()
            return None
        cur.execute("INSERT INTO day_notes (user_id, day, text, health) VALUES (%s, %s, %s, %s) RETURNING id",
                    (user_id, day, text, is_health(text)))
        note_id = int(cur.fetchone()[0])
    conn.commit()
    return note_id


def edit(conn, user_id: int, note_id: int, text: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("UPDATE day_notes SET text = %s, health = %s, updated_at = now() "
                    "WHERE id = %s AND user_id = %s", (text, is_health(text), note_id, user_id))
        n = cur.rowcount
    conn.commit()
    return n > 0


def delete(conn, user_id: int, note_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM day_notes WHERE id = %s AND user_id = %s", (note_id, user_id))
        n = cur.rowcount
    conn.commit()
    return n > 0


def of_day(conn, user_id: int, day: str, tz=None) -> list[dict]:
    """``[{id, text, time}]``, oldest first, for the person themself."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, text, created_at FROM day_notes WHERE user_id = %s AND day = %s "
                    "ORDER BY id", (user_id, day))
        rows = cur.fetchall() or []
    return [{"id": int(r[0]), "text": r[1], "time": r[2].astimezone(tz).strftime("%H:%M")} for r in rows]


def count(conn, user_id: int, d_from: date, d_to: date) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM day_notes WHERE user_id = %s AND day >= %s AND day <= %s",
                    (user_id, d_from.isoformat(), d_to.isoformat()))
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def for_assistant(conn, user_id: int, d_from: date, d_to: date) -> list[dict]:
    """``[{date, text}]`` for a prompt: the newest ``READ_MAX``, oldest first.
    Health notes only while the consent stands."""
    from lib.privacy import has_health_consent
    with conn.cursor() as cur:
        cur.execute("SELECT day, text, health FROM day_notes WHERE user_id = %s AND day >= %s AND day <= %s "
                    "ORDER BY day DESC, id DESC LIMIT %s",
                    (user_id, d_from.isoformat(), d_to.isoformat(), READ_MAX))
        rows = cur.fetchall() or []
    if any(r[2] for r in rows) and not has_health_consent(conn, user_id):
        rows = [r for r in rows if not r[2]]
    return [{"date": r[0], "text": r[1]} for r in reversed(rows)]


def for_review(conn, user_id: int, d_from: date, d_to: date) -> list[dict]:
    """``for_assistant`` for the evening and weekly reviews: they go out even
    when the notes cannot be read."""
    try:
        return for_assistant(conn, user_id, d_from, d_to)
    except Exception as exc:
        from lib.log import error
        error("day_notes_read_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return []


def context_lines(conn, user_id: int, today: date) -> list[str]:
    """The last days' notes for the assistant's memory block."""
    notes = for_assistant(conn, user_id, today - timedelta(days=CONTEXT_DAYS - 1), today)
    return [f"note for {n['date']}: {' '.join(n['text'].split())[:CONTEXT_CHARS]}" for n in notes]
