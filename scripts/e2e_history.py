"""Anomaly checks against a disposable cluster, including simulated delivery."""
import json
import os
from unittest.mock import patch

import e2e_smoke as e
from api import cron_health_monitor as monitor
from lib import database, history_check


def main():
    c = database.get_conn()
    database.init_db(c)
    assert not any(history_check.report(c).values())
    u = e.UID
    meal = """INSERT INTO meals(user_id,date,description,calories,created_at)
              VALUES(%s,'2026-02-04','qa-private',100,%s)"""
    for hour in (8, 10):
        c.execute(meal, (u, f"2026-02-04T{hour:02}:00:00Z"))
    c.execute("INSERT INTO daily_logs(user_id,date,total_calories) VALUES(%s,'2026-02-04',200)", (u,))
    c.commit()
    assert not any(history_check.report(c).values())
    print("ok separate identical meals")
    c.execute(meal, (u, "2026-02-04T10:00:00Z"))
    c.execute("INSERT INTO user_memory_facts(user_id,text) VALUES(%s,'test'),(%s,' TEST ')", (u, u))
    c.execute("INSERT INTO meal_drafts(user_id,analysis,updated_at) VALUES(%s,'{}',now()-interval '2 hours')",
              (u + 1,))
    c.execute("INSERT INTO user_streaks(user_id,current_streak,longest_streak) VALUES(%s,3,1)", (u,))
    c.execute(meal, (u, "2026-02-09T12:00:00Z"))
    c.commit()
    expected = dict.fromkeys(history_check.KEYS, 1)
    expected["affected_users"] = 2
    for _ in range(2):
        assert history_check.report(c) == expected
    print("ok all categories, distinct affected profiles, stable replay")
    out = []
    def capture(chat, text, **kw):
        assert chat == 9876
        out.append(text)
        return {"ok": True}
    with patch.dict(os.environ, QA_HISTORY_MONITOR="1"), patch.object(monitor, "ADMIN_NOTIFY_CHAT_ID", "9876"), \
            patch.object(monitor, "send_message", capture), \
            patch.object(monitor, "_build_report", return_value=("test", {})):
        result = monitor.run_health_monitor()
        assert len(out) == 1 and history_check.summary(expected) in out[0]
        assert "qa-private" not in out[0] and str(u) not in out[0]
        assert "affected_users" in json.dumps(result)
    print("ok synthetic administrator received only counts")
    c.execute(meal, (u, "invalid-time"))
    c.commit()
    assert history_check.report(c)["dates"] == 2
    print("ok invalid timestamp classified")
    c.close()


if __name__ == "__main__":
    main()
