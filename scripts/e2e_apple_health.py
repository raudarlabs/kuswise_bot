"""Apple Health against a real database (lib/apple_health.py). Run with qa_local.py only."""
import os
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import apple_health, database, privacy, targets


def main():
    os.environ["FEATURES"] += ",apple_health=on"
    with database.get_conn() as conn:
        database.init_db(conn)
        base = m.serve(app)
        uid, other, teen = e.UID, e.UID + 1, e.UID + 2
        for owner, age in ((uid, 30), (other, 41), (teen, 15)):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=age, lang="uk", sex="female", goal="maintain", height_cm=170,
                                    weight_kg=70.0, onboarding_step="done", tz="Europe/Kyiv")
            targets.recompute_norm(conn, owner, database.get_profile(conn, owner))

        def call(action, user=uid, expected=200, **kwargs):
            code, data = a.call(base, "tma " + m.init_data(user), dict(action=action, **kwargs))
            assert code == expected, (action, code, data)
            return data

        def one(sql, *args):
            row = conn.execute(sql, args).fetchone()
            conn.commit()
            return row and row[0]

        me = call("me")
        today = me["today"]
        ago = lambda n: (date.fromisoformat(today) - timedelta(days=n)).isoformat()  # noqa: E731
        noon = lambda n: f"{ago(n)}T10:00:00Z"  # noqa: E731
        window = {"from": ago(29), "to": today}
        rest = me["targets"]["kcal"]
        bonus = targets.bonus({"weight_kg": 70})["kcal"]
        wid = lambda n: f"00000000-0000-0000-0000-{n:012d}"  # noqa: E731
        run = {"id": wid(1), "date": today, "kind": "running", "minutes": 42}

        # ---- off: nothing is read, nothing is kept
        assert me["features"]["apple_health"] and me["apple_health_on"] is False
        assert call("apple_health_get") == {"available": True, "on": False}
        call("apple_health_sync", expected=409, **window, days=[{"date": today, "steps": 5000}])
        assert one("SELECT count(*) FROM health_days") == 0
        call("apple_health_set", expected=400)
        call("apple_health_set", user=teen, on=True, expected=403)
        assert call("me", user=teen)["features"]["apple_health"] is False
        print("ok off by default, adults only")

        # ---- on
        assert call("apple_health_set", on=True)["on"] is True
        assert privacy.consent_status(conn, uid, apple_health.CONSENT) == "granted"
        assert call("me")["apple_health_on"] is True
        old_run = {**run, "id": wid(2), "date": ago(3)}
        days = [{"date": ago(n), "steps": 6000 + 1000 * n} for n in range(7)]
        got = call("apple_health_sync", **window, days=days, workouts=[run, old_run])
        assert got["today"] == {"steps": 6000, "training_from_health": True}
        assert got["week"]["avg_steps"] == 9500, "today is not over, so it is not in the average"
        assert got["week"]["workouts"] == 2 and got["synced_at"]
        me = call("me")
        assert me["training_today"] and me["targets"]["kcal"] == rest + bonus
        assert one("SELECT count(*) FROM training_marks WHERE date = %s", ago(3)) == 0, "past norms stay"
        assert call("training_get")["today"]["trained"] is True
        assert call("training_get")["today"]["from_health"] is True
        again = call("apple_health_sync", **window, days=days, workouts=[run, old_run])
        assert {**again, "synced_at": 0} == {**got, "synced_at": 0}
        assert one("SELECT count(*) FROM health_workouts") == 2 and one("SELECT count(*) FROM health_days") == 7
        assert call("progress", period="week")["activity"]["avg_steps"] == 9500
        assert "activity" not in call("progress", user=other, period="week")
        print("ok steps and workouts, the same window twice")

        # ---- the user's own word wins; an empty answer deletes nothing
        call("training_set", today=False)
        call("apple_health_sync", **window, workouts=[run, old_run])
        assert call("me")["training_today"] is False
        assert call("training_get")["today"]["from_health"] is False
        conn.execute("DELETE FROM training_marks")
        conn.commit()
        call("apple_health_sync", **window, workouts=[run])
        assert one("SELECT count(*) FROM health_workouts") == 1, "a workout deleted in Health"
        assert call("me")["training_today"] is True
        call("apple_health_sync", **window)
        assert one("SELECT count(*) FROM health_workouts") == 1 and one("SELECT count(*) FROM health_days") == 7
        call("apple_health_sync", **window, workouts=[{**run, "kind": "walking", "minutes": 50}])
        assert call("me")["training_today"] is False, "corrected in Health: no longer a training day"
        print("ok own mark, deleted workout, closed access")

        # ---- weight
        call("apple_health_sync", **window, weights=[
            {"date": ago(5), "kg": 72.4, "at": noon(5)}, {"date": ago(2), "kg": 71.6, "at": noon(2)}])
        assert call("profile_get")["weight_kg"] == 71.6
        from lib.config import calorie_target_from_profile
        assert call("me")["targets"]["kcal"] == calorie_target_from_profile(71.6, "maintain", None, 30)
        assert [w["kg"] for w in call("progress", period="month")["weight"]] == [72.4, 71.6]
        call("weight_add", kg=71.0)
        call("apple_health_sync", **window, weights=[{"date": ago(2), "kg": 71.8, "at": noon(2)}])
        assert call("profile_get")["weight_kg"] == 71.0, "an older weigh-in does not replace today's"
        assert one("SELECT count(*) FROM weight_history WHERE health_day IS NOT NULL") == 2
        now = datetime.now(timezone.utc).isoformat()
        call("apple_health_sync", **window, weights=[{"date": today, "kg": 73, "at": now}])
        assert call("profile_get")["weight_kg"] == 71.0, "typed in KusWise today"
        assert one("SELECT count(*) FROM weight_history WHERE health_day = %s", today) == 0
        print("ok weight")

        # ---- the user's own norm stays; a norm of ours moves
        database.update_profile(conn, uid, daily_calorie_target=1777)
        conn.execute("DELETE FROM weight_history WHERE health_day IS NULL")
        conn.commit()
        call("apple_health_sync", **window, weights=[{"date": today, "kg": 74, "at": now}])
        p = database.get_profile(conn, uid)
        assert p["weight_kg"] == 74 and p["daily_calorie_target"] == 1777
        assert p["recommended_calorie_target"] == calorie_target_from_profile(74, "maintain", None, 30)
        print("ok own norm")

        # ---- AI prompts and the Monday question
        from lib import memory
        from lib.config import profile_summary_line
        to = date.fromisoformat(today)
        assert p["weight_from_health"] is True and "74" not in profile_summary_line(p)
        mine = memory.HistoryTools(conn, uid, to, None, imported_weights=True).run(
            "weight_log", {"date_from": ago(29), "date_to": today})
        hers = memory.HistoryTools(conn, uid, to, None).run("weight_log", {"date_from": ago(29), "date_to": today})
        assert len(mine["entries"]) == 3 and not hers["entries"] and "Apple Health" in hers["note"]
        from lib import recap, summary
        with patch.object(recap, "render_recap_png", return_value=b"") as card:
            recap.build_user_recap(conn, uid, p, "QA")
        assert "74" not in str(card.call_args), "the picture to share"
        assert summary.weights_between(conn, uid, ago(29), today)
        assert not summary.weights_between(conn, uid, ago(29), today, imported=False)
        assert not [x for x in database.get_recent_events(conn) if x["kind"] == "weight"]
        assert not any(database.get_weight_outcomes(conn).values())
        call("apple_health_sync", **window, workouts=[run])
        assert targets.profile_for_day(conn, uid, p)["_training_from_health"] is True
        targets.set_mark(conn, uid, today, True)
        assert "_training_from_health" not in targets.profile_for_day(conn, uid, p)
        assert apple_health.fresh_weight(conn, uid) and not apple_health.fresh_weight(conn, other)
        conn.commit()
        print("ok AI prompts and weekly question")

        # ---- export, a failed sync, switching off
        tables = privacy.export_user_data(conn, uid)["tables"]
        assert {"health_days", "health_workouts", "apple_health_links"} <= set(tables)
        assert privacy.export_json_bytes({"x": tables})
        with patch.object(apple_health, "_save_weights", side_effect=RuntimeError("QA")):
            call("apple_health_sync", **window, days=[{"date": today, "steps": 1}], expected=500)
        assert one("SELECT steps FROM health_days WHERE user_id = %s AND date = %s", uid, today) == 6000
        call("apple_health_set", user=other, on=True)
        call("apple_health_sync", user=other, **window, workouts=[{**run}], days=days)
        assert call("apple_health_set", on=False) == {"available": True, "on": False}
        assert one("SELECT count(*) FROM health_days WHERE user_id = %s", uid) == 0
        assert one("SELECT count(*) FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL", uid) == 3
        assert privacy.consent_status(conn, uid, apple_health.CONSENT) == "revoked"
        call("apple_health_sync", expected=409, **window, days=days)
        call("apple_health_set", on=True)
        call("apple_health_set", on=False, weights=True)
        assert one("SELECT count(*) FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL", uid) == 0
        assert call("profile_get")["weight_kg"] == 74
        call("weight_add", kg=73.5)
        assert database.get_profile(conn, uid)["weight_from_health"] is False
        print("ok export, failure and switching off")

        # ---- withdrawing the general health consent takes it too; delete leaves nothing
        assert one("SELECT count(*) FROM training_marks WHERE user_id = %s", other) == 1
        call("consent_set", user=other, decision="revoke")
        assert one("SELECT count(*) FROM training_marks WHERE user_id = %s", other) == 0
        assert call("me", user=other)["apple_health_on"] is False
        assert privacy.consent_status(conn, other, apple_health.CONSENT) == "revoked"
        call("apple_health_set", user=other, on=True)
        call("apple_health_sync", user=other, **window, workouts=[run], days=days,
             weights=[{"date": ago(1), "kg": 80, "at": noon(1)}])
        call("account_delete", user=other, confirm="DELETE")
        for table in ("health_days", "health_workouts", "apple_health_links", "training_marks", "weight_history"):
            assert one(f"SELECT count(*) FROM {table} WHERE user_id = %s", other) == 0, table
        print("ok consent and account deletion")


if __name__ == "__main__":
    main()
