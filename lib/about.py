"""«About you»: three short answers that shape advice (table ``user_about``,
migration 241). Set from the app's "Kus about you" screen (``about_get`` /
``about_set`` in lib/app_api.py); read by the assistant's prompt
(``lib.memory.context_block``) and the recipe idea (``hint``).

Each answer is a choice 1..3 or None. The prompt text is ours (English,
fixed), never the user's words, so it needs no untrusted wrapper.
"""
from __future__ import annotations

from lib.log import error

FIELDS = ("cooking", "obstacle", "budget")
CHOICES = (1, 2, 3)

_PROMPT: dict[str, dict[int, str]] = {
    "cooking": {
        1: "cooks at home most days",
        2: "cooks at home a few times a week",
        3: "rarely cooks: prefer ready or no-cook options and very simple recipes",
    },
    "obstacle": {
        1: "has little time for food: prefer quick dishes (15 minutes or less)",
        2: "often has no idea what to cook: name concrete dishes, not general advice",
        3: "has an irregular schedule: prefer food that keeps and can be eaten at any hour",
    },
    "budget": {
        1: "keeps food costs low: prefer cheap, simple, seasonal ingredients",
        2: "has an ordinary food budget",
        3: "price does not matter",
    },
}


def clean(value) -> int | None:
    """1..3, or None for anything else (bool is not a choice)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value in CHOICES else None


def get(conn, user_id: int) -> dict[str, int | None]:
    with conn.cursor() as cur:
        cur.execute("SELECT cooking, obstacle, budget FROM user_about WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return {f: (clean(int(row[i])) if row and row[i] is not None else None) for i, f in enumerate(FIELDS)}


def set_answers(conn, user_id: int, patch: dict[str, int | None]) -> dict[str, int | None]:
    """Writes the given answers (None clears one); the rest stay. Unknown
    keys are ignored: the column names below come from ``FIELDS`` only."""
    cols = [f for f in FIELDS if f in patch]
    if cols:
        values = [patch[f] for f in cols]
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO user_about (user_id, {', '.join(cols)}) "
                f"VALUES (%s, {', '.join(['%s'] * len(cols))}) "
                f"ON CONFLICT (user_id) DO UPDATE SET "
                f"{', '.join(f'{c} = EXCLUDED.{c}' for c in cols)}, updated_at = now()",
                [user_id, *values],
            )
        conn.commit()
    return get(conn, user_id)


def lines(answers: dict[str, int | None]) -> list[str]:
    return [_PROMPT[f][answers[f]] for f in FIELDS if answers.get(f) in CHOICES]


def context_lines(conn, user_id: int) -> list[str]:
    """Lines for the assistant's memory block; empty on any error."""
    try:
        return lines(get(conn, user_id))
    except Exception as exc:
        error("about_read_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return []


def hint(conn, user_id: int) -> str:
    """One directive for the recipe idea; "" when nothing is answered."""
    got = context_lines(conn, user_id)
    return ("The user " + "; ".join(got) + ".") if got else ""
