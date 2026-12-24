"""Apple Health against a real database (lib/apple_health.py). Run with qa_local.py only."""
import os
import time
from datetime import date, datetime, timedelta, timezone
from threading import Thread
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import account_merge, apple_health, database, energy, privacy, targets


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
        norm = lambda kg: energy.estimate({"weight_kg": kg, "height_cm": 170, "age": 30, "sex": "female",  # noqa: E731
                                           "goal": "maintain"})["kcal"]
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

        # ---- sleep: only after its own yes
        night = lambda n, minutes=430: {"date": ago(n), "minutes": minutes, "start": "23:40", "end": "07:05"}  # noqa: E731
        version = "SELECT text_version FROM user_consents WHERE user_id = %s AND kind = %s"
        call("apple_health_sync", **window, nights=[night(0)])
        assert one("SELECT count(*) FROM health_nights") == 0, "not agreed to"
        assert call("apple_health_set", user=other, on=True, sleep=False)["on"] is False, "stopping sleep never connects"
        assert call("me")["apple_health_sleep"] is False and "sleep" not in call("apple_health_get")
        assert "apple_health_sleep" not in call("me", user=teen)
        assert one(version, uid, apple_health.CONSENT) == apple_health.CONSENT_VERSION
        call("apple_health_set", on=True, sleep="yes", expected=400)
        assert call("apple_health_set", on=True, sleep=True)["sleep"] is None
        assert one(version, uid, apple_health.CONSENT) == apple_health.CONSENT_VERSION_SLEEP
        assert call("me")["apple_health_sleep"] is True
        got = call("apple_health_sync", **window, nights=[night(1, 420), night(0, 440)])
        assert got["sleep"]["avg_minutes"] == 430 and [n["date"] for n in got["sleep"]["nights"]] == [ago(1), ago(0)]
        call("apple_health_sync", **window)
        assert one("SELECT count(*) FROM health_nights") == 2, "an empty answer deletes nothing"
        # The app leaves out the first night of its window (cut in half): the stored one stays.
        call("apple_health_sync", **{**window, "from": ago(1)}, nights=[night(0, 400)])
        got = call("progress", period="week")
        assert [n["minutes"] for n in got["sleep"]["nights"]] == [420, 400]
        assert got["activity"]["workout_list"][0] == {"date": today, "kind": "running", "minutes": 42}
        assert today in got["training"]["days"] and got["training"]["bonus_kcal"] == bonus
        call("apple_health_set", on=True)
        assert call("me")["apple_health_sleep"] is True, "an older app connecting again changes nothing"
        assert "sleep" not in call("apple_health_set", on=True, sleep=False)
        assert one("SELECT count(*) FROM health_nights") == 0 and one("SELECT count(*) FROM health_days") == 7
        call("apple_health_set", on=True, sleep=True)
        call("apple_health_sync", **window, nights=[night(0)])
        print("ok sleep")

        # ---- details: only after their own yes
        hours = [0] * 8 + [500] * 12 + [0] * 4
        beat = {"start": "18:10", "end": "18:54", "sec": 2520, "kcal": 398, "m": 5800, "hr": 142, "hr_max": 168,
                "curve": [120, 125, 150, 160, None, 155]}
        moved = {"kcal": 512, "m": 7600, "active": 51, "floors": 9, "hours": hours}
        slept = {"stages": [[2, 3600], [0, 300], [3, 1800]], "hr": 56, "br": 14.5}
        rich = dict(days=[{"date": ago(n), "steps": 6000, "detail": moved} for n in range(6)],
                    workouts=[{**run, "detail": beat}, old_run], nights=[{**night(0), "detail": slept}])
        kept = ("SELECT (SELECT count(*) FROM health_days WHERE detail IS NOT NULL) + (SELECT count(*) FROM health_workouts "
                "WHERE detail IS NOT NULL) + (SELECT count(*) FROM health_nights WHERE detail IS NOT NULL)")
        call("apple_health_sync", **window, **rich)
        assert one(kept) == 0 and call("me")["apple_health_details"] is False, "not agreed to"
        got = call("apple_health_day", date=today)
        assert got["steps"] == 6000 and got["move"] is None and got["workouts"][0]["detail"] is None and got["night"]["detail"] is None
        call("apple_health_set", on=True, details="yes", expected=400)
        call("apple_health_set", on=True, sleep=True, details=False, expected=400)
        assert call("apple_health_set", user=other, on=True, details=False)["on"] is False, "stopping details never connects"
        assert call("apple_health_set", on=True, details=True)["details"] is True
        assert one(version, uid, apple_health.CONSENT) == apple_health.CONSENT_VERSION_DETAILS
        assert call("me")["apple_health_sleep"] is True, "sleep stays as it was"
        call("apple_health_sync", **window, **rich)
        got = call("apple_health_day", date=today)
        assert got["move"] == moved and got["night"]["detail"] == slept
        assert got["usual"] == {"days": 5, "steps": 6000, "kcal": 512, "hours": hours}
        # 30 years: the top is 190, hard from 133.
        assert got["workouts"] == [{"date": today, "kind": "running", "minutes": 42, "detail": beat,
                                    "effort": {"easy": 0, "moderate": 17, "hard": 25, "from_moderate": 95, "from_hard": 133}}]
        assert call("progress", period="week")["activity"]["workout_list"][0]["kcal"] == 398
        assert "kcal" not in call("progress", period="week")["activity"]["workout_list"][1]
        # An older app, or a short sync without details of older days: what was known stays, but not with another night.
        call("apple_health_sync", **window, days=[{"date": today, "steps": 6500}], workouts=[run, old_run], nights=[night(0)])
        got = call("apple_health_day", date=today)
        rest = {k: v for k, v in moved.items() if k != "hours"}
        assert got["steps"] == 6500 and got["move"] == rest, "hours of 6000 steps say nothing about 6500"
        assert got["workouts"][0]["detail"] == beat and got["night"]["detail"] == slept
        # A second iPhone without access to heart rate or calories takes nothing away,
        # and its own time does not change the pace.
        call("apple_health_sync", **window, **rich)
        call("apple_health_sync", **window, days=[{"date": today, "steps": 6000, "detail": {"hours": hours}}],
             workouts=[{**run, "detail": {"start": "18:10", "end": "18:54", "sec": 2700}}, old_run],
             nights=[{**night(0), "detail": {"stages": slept["stages"]}}])
        got = call("apple_health_day", date=today)
        assert got["move"] == moved and got["workouts"][0]["detail"] == beat and got["night"]["detail"] == slept
        # More steps, no hours: the hours of fewer steps go, the rest stays.
        call("apple_health_sync", **window, days=[{"date": today, "steps": 6900, "detail": {"kcal": 530}}])
        assert call("apple_health_day", date=today)["move"] == {**rest, "kcal": 530}
        call("apple_health_sync", **window, nights=[night(0, 431)])
        assert call("apple_health_day", date=today)["night"]["detail"] is None
        for wrong, code in (({"date": "x"}, 400), ({}, 400), ({"date": ago(-5)}, 400)):
            call("apple_health_day", **wrong, expected=code)
        call("apple_health_day", user=teen, date=today, expected=403)
        assert call("apple_health_day", user=other, date=today)["workouts"] == [], "nobody else's"
        call("apple_health_sync", **window, **rich)
        got = call("apple_health_set", on=True, details=False)
        assert got["on"] is True and got["details"] is False and got["sleep"] and one(kept) == 0
        assert one("SELECT count(*) FROM health_workouts") == 2 and one("SELECT count(*) FROM health_days") == 7
        call("apple_health_sync", **window, days=days, workouts=[run, old_run], nights=[night(0)])
        print("ok details")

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
        assert call("profile_get")["weight_kg"] == 70, "typed on an unknown day, maybe later than these"
        conn.execute("INSERT INTO weight_history (user_id, weight_kg, source, recorded_at) "
                     "VALUES (%s, 70, 'app', now() - interval '20 days')", (uid,))
        conn.commit()
        two = [{"date": ago(5), "kg": 72.4, "at": noon(5)}, {"date": ago(2), "kg": 71.6, "at": noon(2)}]
        call("apple_health_sync", **window, weights=two)
        assert call("profile_get")["weight_kg"] == 71.6
        assert call("me")["targets"]["kcal"] == norm(71.6) != rest
        assert [w["kg"] for w in call("progress", period="month")["weight"]] == [70, 72.4, 71.6]

        # A failure between the weigh-ins and the profile leaves neither.
        wrong = {"date": ago(1), "kg": 107, "at": noon(1)}
        with patch.object(apple_health, "_apply_weight", side_effect=RuntimeError("QA")):
            call("apple_health_sync", **window, weights=[*two, wrong], expected=500)
        assert one("SELECT count(*) FROM weight_history WHERE health_day = %s", ago(1)) == 0
        # A guest on the scale, then deleted in Apple Health.
        call("apple_health_sync", **window, weights=[*two, wrong])
        assert call("profile_get")["weight_kg"] == 107
        call("apple_health_sync", **window)
        assert call("profile_get")["weight_kg"] == 107, "an empty list changes nothing"
        call("apple_health_sync", **window, weights=two)
        assert call("profile_get")["weight_kg"] == 71.6
        # Another time zone: the same weigh-ins on other days, not twice.
        moved = [{**w, "date": (date.fromisoformat(w["date"]) - timedelta(days=1)).isoformat()} for w in two]
        call("apple_health_sync", **window, weights=moved)
        assert [w["date"] for w in call("progress", period="month")["weight"]][1:] == [ago(6), ago(3)]
        call("apple_health_sync", **window, weights=two)
        call("weight_add", kg=71.0)
        call("apple_health_sync", **window, weights=[two[0], {"date": ago(2), "kg": 71.8, "at": noon(2)}])
        assert call("profile_get")["weight_kg"] == 71.0, "an older weigh-in does not replace today's"
        assert one("SELECT count(*) FROM weight_history WHERE health_day IS NOT NULL") == 2
        now = datetime.now(timezone.utc).isoformat()
        call("apple_health_sync", **window, weights=[*two, {"date": today, "kg": 73, "at": now}])
        assert call("profile_get")["weight_kg"] == 71.0, "typed in KusWise today"
        assert one("SELECT count(*) FROM weight_history WHERE health_day = %s", today) == 0
        print("ok weight")

        # ---- the user's own norm stays; a norm of ours moves
        database.update_profile(conn, uid, daily_calorie_target=1777, energy_manual=True)  # as the chat stores it
        conn.execute("DELETE FROM weight_history WHERE health_day IS NULL")
        conn.commit()
        call("apple_health_sync", **window, weights=[*two, {"date": today, "kg": 74, "at": now}])
        p = database.get_profile(conn, uid)
        assert p["weight_kg"] == 74 and p["daily_calorie_target"] == 1777
        assert p["recommended_calorie_target"] == norm(74)
        # Own macros: neither the weight nor a workout from the watch moves them.
        call("nutrition_targets_set", macros={"protein": 120, "fat": 70, "carbs": 200})
        call("apple_health_sync", **window, workouts=[run], weights=[*two, {"date": today, "kg": 75, "at": now}])
        me = call("me")
        assert me["training_today"] and me["targets"]["kcal"] == 1910 and me["targets"]["protein"] == 120
        # Back to the calculation: today's weight and one workout.
        call("nutrition_targets_set", macros=None)
        assert call("me")["targets"]["kcal"] == norm(75) + targets.bonus({"weight_kg": 75})["kcal"]
        call("apple_health_sync", **window, workouts=[{**run, "kind": "walking", "minutes": 50}],
             weights=[*two, {"date": today, "kg": 74, "at": now}])
        assert call("me")["targets"]["kcal"] == norm(74)
        p = database.get_profile(conn, uid)
        print("ok own norm, own macros")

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
            from api import admin_stats, cron_weekly_weight_checkin as cron
            database.save_meal(conn, uid, "lunch", {"description": "QA", "nutrition": {"calories": 500}}, "", "", day=today)
            with patch.object(cron, "send_photo", return_value={"ok": True}):
                assert cron._send_weekly_recap_for(conn, uid)
        assert card.call_count == 2 and all(c.args[0]["weight_delta"] is None for c in card.call_args_list), "pictures to share"
        assert "74.0" not in admin_stats.build_html()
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
        assert {"health_days", "health_workouts", "health_nights", "apple_health_links"} <= set(tables)
        assert privacy.export_json_bytes({"x": tables})
        with patch.object(apple_health, "_mark_training", side_effect=RuntimeError("QA")):
            call("apple_health_sync", **window, days=[{"date": today, "steps": 1}], expected=500)
        assert one("SELECT steps FROM health_days WHERE user_id = %s AND date = %s", uid, today) == 6000
        call("apple_health_set", user=other, on=True)
        call("apple_health_sync", user=other, **window, workouts=[{**run}], days=days)
        assert call("apple_health_set", on=False) == {"available": True, "on": False}
        assert one("SELECT count(*) FROM health_days WHERE user_id = %s", uid) == 0
        assert one("SELECT count(*) FROM health_nights WHERE user_id = %s", uid) == 0
        assert one("SELECT count(*) FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL", uid) == 3
        assert privacy.consent_status(conn, uid, apple_health.CONSENT) == "revoked"
        call("apple_health_sync", expected=409, **window, days=days)
        call("apple_health_set", on=True)
        call("apple_health_set", on=False, weights=True)
        assert one("SELECT count(*) FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL", uid) == 0
        assert call("profile_get")["weight_kg"] == 74
        call("weight_add", kg=73.5)
        assert database.get_profile(conn, uid)["weight_from_health"] is False
        conn.execute("UPDATE weight_history SET recorded_at = now() - interval '9 days' WHERE user_id = %s", (uid,))
        conn.commit()
        call("apple_health_set", on=True)
        call("apple_health_sync", **window, weights=two)
        assert call("profile_get")["weight_kg"] == 71.6
        call("apple_health_set", on=False, weights=True)
        p = database.get_profile(conn, uid)
        assert p["weight_kg"] == 73.5 and not p["weight_from_health"], "back to the weight typed in KusWise"
        assert p["recommended_calorie_target"] == norm(73.5)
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
        # Withdrawing consent while a sync is running: the sync leaves nothing behind.
        save, threads = apple_health._save_days, []

        def revoke():
            with database.get_conn() as second:
                privacy.revoke_health_consent(second, other)

        def slow(cur, user_id, rows, details):
            threads.append(Thread(target=revoke))
            threads[0].start()
            time.sleep(0.5)
            save(cur, user_id, rows, details)

        with patch.object(apple_health, "_save_days", slow):
            call("apple_health_sync", user=other, **window, workouts=[run], days=days, weights=two)
        threads[0].join(10)
        left = ("SELECT (SELECT count(*) FROM health_days WHERE user_id = %s) + (SELECT count(*) FROM health_workouts "
                "WHERE user_id = %s) + (SELECT count(*) FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL)")
        assert one(left, other, other, other) == 0
        # The age turned out to be under 18.
        call("apple_health_set", user=other, on=True)
        call("apple_health_sync", user=other, **window, workouts=[run], days=days, weights=two)
        assert one(left, other, other, other) == 10
        database.update_profile(conn, other, age=16)
        assert one(left, other, other, other) == 0 and apple_health.link(conn, other) is None
        database.update_profile(conn, other, age=41)
        call("apple_health_set", user=other, on=True)
        call("apple_health_sync", user=other, **window, workouts=[run], days=days, weights=two)
        # Joining two accounts: nights come along only where the account that stays shares sleep.
        call("apple_health_set", user=other, on=True, sleep=True)
        call("apple_health_sync", user=other, **window, nights=[night(0), night(1)])
        assert one("SELECT count(*) FROM health_nights WHERE user_id = %s", other) == 2
        for linked, kept in ((False, 2), (True, 0)):
            with conn.transaction(force_rollback=True), conn.cursor() as cur:
                if linked:
                    cur.execute("INSERT INTO apple_health_links (user_id, since) VALUES (%s, %s)", (uid, today))
                privacy.set_consent(conn, uid, privacy.STATUS_GRANTED, commit=False)
                account_merge.merge(cur, other, uid)
                cur.execute("SELECT count(*) FROM health_nights WHERE user_id = %s", (uid,))
                assert cur.fetchone()[0] == kept, linked
        call("apple_health_set", user=other, on=True, details=True)
        call("apple_health_sync", user=other, **window, workouts=[{**run, "detail": beat}])
        for agreed in (False, True):
            with conn.transaction(force_rollback=True), conn.cursor() as cur:
                cur.execute("INSERT INTO apple_health_links (user_id, since, details) VALUES (%s, %s, %s)", (uid, today, agreed))
                privacy.set_consent(conn, uid, privacy.STATUS_GRANTED, commit=False)
                account_merge.merge(cur, other, uid)
                cur.execute("SELECT count(*), count(detail) FROM health_workouts WHERE user_id = %s", (uid,))
                assert cur.fetchone() == (1, int(agreed)), agreed
        call("account_delete", user=other, confirm="DELETE")
        for table in ("health_days", "health_workouts", "health_nights", "apple_health_links", "training_marks", "weight_history"):
            assert one(f"SELECT count(*) FROM {table} WHERE user_id = %s", other) == 0, table
        print("ok consent and account deletion")


if __name__ == "__main__":
    main()
