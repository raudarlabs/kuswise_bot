"""The app's "Kus about you" actions end to end on a throwaway local
Postgres (see scripts/e2e_smoke.py: Telegram and OpenAI are faked). Never Neon.

memory_list dishes + portion, memory_dish_hide, memory_add (added,
duplicate, health, full, bad), about_get / about_set, the assistant's and
the recipe idea's prompt, memory_clear, account deletion.
Usage: .venv/bin/python scripts/e2e_about.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import e2e_app_api as a  # noqa: E402
import e2e_miniapp as m  # noqa: E402
import e2e_smoke as e  # noqa: E402

call, check, FAIL = a.call, a.check, a.FAIL
PROMPTS: list[str] = []
_orig_create = e._Completions.create


def _create(self, **kw):
    PROMPTS.append(json.dumps(kw.get("messages"), ensure_ascii=False, default=str))
    return _orig_create(self, **kw)


e._Completions.create = _create


def ok(name, cond, detail=""):
    check(name, (200, {"detail": str(detail)[:200]}), pred=lambda _: bool(cond))


def q(conn, sql, *p):
    with conn.cursor() as cur:
        cur.execute(sql, p)
        r = cur.fetchone()
    conn.commit()
    return r


def main():
    from api import app as app_http
    from lib import memory
    from lib.database import get_conn, init_db
    conn = get_conn()
    init_db(conn)
    uid = e.UID
    e.text("/start")
    pending = memory.propose_fact(conn, uid, "likes pears")
    memory.add_fact(conn, uid, "Likes Pears")
    ok("proposal after manual entry", pending and memory.confirm_fact(conn, uid, pending) == "gone")
    expired = memory.propose_fact(conn, uid, "likes apples")
    q(conn, "UPDATE user_memory_facts SET created_at = now() - interval '25 hours' WHERE id = %s RETURNING id", expired)
    ok("expired proposal", expired and memory.confirm_fact(conn, uid, expired) == "gone")
    memory.clear(conn, uid)
    base = m.serve(app_http)
    tma = "tma " + m.init_data(uid)
    call(base, tma, {"action": "settings_set", "quick_log": True})
    for _ in range(3):
        call(base, tma, {"action": "meal_add", "text": "борщ з хлібом"})  # noqa: i18n

    lst = check("memory_list has dishes", call(base, tma, {"action": "memory_list"}),
                pred=lambda b: b["facts"] == [] and len(b["dishes"]) == 1 and b["dishes"][0]["times"] == 3
                and b["dishes"][0]["name"] == "borscht with bread" and b["dishes"][0]["portion_g"] == 430)
    dish = (lst.get("dishes") or [{}])[0].get("name", "")
    check("memory_dish_hide", call(base, tma, {"action": "memory_dish_hide", "name": dish}), pred=lambda b: b["ok"])
    check("…hidden for good", call(base, tma, {"action": "memory_list"}), pred=lambda b: b["dishes"] == [])
    check("hide again is fine", call(base, tma, {"action": "memory_dish_hide", "name": dish}))

    add = check("memory_add", call(base, tma, {"action": "memory_add", "text": "  Не їм:   гриби, оливки "}),  # noqa: i18n
                pred=lambda b: b["fact"]["text"] == "Не їм: гриби, оливки" and b["fact"]["kind"] == "fact"  # noqa: i18n
                and b["fact"]["id"] > 0 and b["fact"]["created_at"] and b["duplicate"] is False)
    fid = (add.get("fact") or {}).get("id")
    check("memory_add same text: the same fact", call(base, tma, {"action": "memory_add", "text": "не їм: гриби, оливки"}),  # noqa: i18n
          pred=lambda b: b["fact"]["id"] == fid and b["duplicate"] is True)
    check("memory_add health -> 422 with a message",
          call(base, tma, {"action": "memory_add", "text": "Не їм: арахіс, алергія"}), 422,  # noqa: i18n
          pred=lambda b: b["error"] == "health" and "Здоров" in b["message"])  # noqa: i18n
    check("memory_add empty -> 400", call(base, tma, {"action": "memory_add", "text": " "}), 400)
    check("memory_add too long -> 400", call(base, tma, {"action": "memory_add", "text": "x" * 201}), 400)
    check("memory_list shows the fact", call(base, tma, {"action": "memory_list"}),
          pred=lambda b: [f["id"] for f in b["facts"]] == [fid])

    check("about_get empty", call(base, tma, {"action": "about_get"}),
          pred=lambda b: b == {"cooking": None, "obstacle": None, "budget": None})
    check("about_set one", call(base, tma, {"action": "about_set", "budget": 1}),
          pred=lambda b: b == {"cooking": None, "obstacle": None, "budget": 1})
    check("about_set the rest", call(base, tma, {"action": "about_set", "cooking": 3, "obstacle": 1}),
          pred=lambda b: b == {"cooking": 3, "obstacle": 1, "budget": 1})
    check("about_set null clears one", call(base, tma, {"action": "about_set", "obstacle": None}),
          pred=lambda b: b == {"cooking": 3, "obstacle": None, "budget": 1})
    check("about_set bad -> 400", call(base, tma, {"action": "about_set", "budget": 5}), 400)
    check("about_set nothing -> 400", call(base, tma, {"action": "about_set"}), 400)
    check("about_get", call(base, tma, {"action": "about_get"}),
          pred=lambda b: b == {"cooking": 3, "obstacle": None, "budget": 1})

    PROMPTS.clear()
    check("ask", call(base, tma, {"action": "ask", "message": "що приготувати на вечерю?"}))  # noqa: i18n
    every = "\n".join(PROMPTS)
    ok("assistant prompt has budget + cooking + the fact", "keeps food costs low" in every and "rarely cooks" in every
       and "гриби" in every, every[-300:])  # noqa: i18n
    PROMPTS.clear()
    r = call(base, tma, {"action": "suggest_meal"})
    every = "\n".join(PROMPTS)
    ok("recipe idea prompt has the answers", r[0] == 200 and "keeps food costs low" in every and "rarely cooks" in every,
       (r[0], every[-300:]))

    for i in range(memory.MAX_FACTS - 1):
        memory.add_fact(conn, uid, f"fact number {i}")
    check("memory_add when full -> 409", call(base, tma, {"action": "memory_add", "text": "one more fact"}), 409,
          pred=lambda b: b["error"] == "full" and b["message"])
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_memory_facts (user_id, kind, text, status, source, confirmed_at) "
                    "VALUES (%s, 'habit', 'eats late on Fridays', 'confirmed', 'auto', now())", (uid,))
    conn.commit()
    check("memory_clear", call(base, tma, {"action": "memory_clear"}),
          pred=lambda b: b["deleted"] == memory.MAX_FACTS + 1)
    check("nothing left on the card", call(base, tma, {"action": "memory_list"}),
          pred=lambda b: b["facts"] == [] and b["dishes"] == [])
    ok("the note is remembered as removed", q(conn, "SELECT COUNT(*) FROM user_memory_facts WHERE user_id = %s "
                                               "AND kind = 'habit_removed'", uid)[0] == 1)
    ok("the hidden dish stays hidden", q(conn, "SELECT COUNT(*) FROM user_memory_facts WHERE user_id = %s "
                                          "AND kind = 'hidden_dish'", uid)[0] == 1)
    check("memory_clear again: 0", call(base, tma, {"action": "memory_clear"}), pred=lambda b: b["deleted"] == 0)
    check("about answers survive memory_clear", call(base, tma, {"action": "about_get"}), pred=lambda b: b["budget"] == 1)

    check("account_delete", call(base, tma, {"action": "account_delete", "confirm": "DELETE"}))
    ok("no about row left", q(conn, "SELECT COUNT(*) FROM user_about WHERE user_id = %s", uid)[0] == 0)

    conn.close()
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err)
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
