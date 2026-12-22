"""The Mifflin norm with own macros, teenagers and old rows. Run with qa_local.py only."""
import os

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import database, energy, targets
from lib.config import calorie_target_from_profile

BODY = {"age": 35, "sex": "male", "height_cm": 180, "weight_kg": 80.0, "goal": "maintain"}
CUSTOM = {"protein": 120, "fat": 70, "carbs": 200}      # 1910 kcal


def main():
    os.environ["FEATURES"] += ",teen_mode=on,age_check=on"
    with database.get_conn() as conn:
        database.init_db(conn)
        base = m.serve(app)
        uid, old, short, teen, ageless = range(e.UID, e.UID + 5)

        def call(action, user=uid, expected=200, **kwargs):
            code, data = a.call(base, "tma " + m.init_data(user), dict(action=action, **kwargs))
            assert code == expected, (action, code, data)
            return data

        def person(user, **fields):
            database.ensure_profile_row(conn, user)
            database.update_profile(conn, user, lang="uk", tz="Europe/Kyiv", onboarding_step="done", **fields)

        def raw(user, **fields):
            """Rows as an earlier release left them."""
            sets = ", ".join(f"{k} = %s" for k in fields)
            conn.execute(f"UPDATE user_profiles SET {sets} WHERE user_id = %s", (*fields.values(), user))
            conn.commit()

        def kcal(user=uid):
            return call("me", user=user)["targets"]["kcal"]

        def said(text, user=uid):
            n = len(e.SENT)
            e.text(text, uid=user)
            return str(e.SENT[n:])

        # ---- the calculation: 10*80 + 6.25*180 - 5*35 + 5 = 1755 at rest, x 1.2
        person(uid, **BODY)
        assert call("me")["energy_ready"] is True and kcal() == 2106
        assert call("profile_set", activity="moderate")["energy"]["bmr"] == 1755 and kcal() == 2720
        call("profile_set", activity="nonsense", expected=400)
        call("weight_add", kg=79)
        assert kcal() == 2705, "a weigh-in moves the norm"
        bonus = targets.bonus({"weight_kg": 79})["kcal"]
        call("training_set", today=True)
        assert kcal() == 2705 + bonus and call("day")["targets"]["kcal"] == 2705 + bonus
        assert database.get_profile(conn, uid)["daily_calorie_target"] == 2705, "the bonus is never stored"
        assert "2705" in said("/energy") and "2705" in said("/profile")
        print("ok calculation, activity, weigh-in and workout")

        # ---- own macros stand above it
        got = call("nutrition_targets_set", macros=CUSTOM)
        assert got["manual"] is True and got["manual_macros"] == CUSTOM
        call("weight_add", kg=90)
        call("profile_set", activity="athlete", height_cm=190)
        me = call("me")
        assert me["targets"]["kcal"] == 1910 and me["targets"]["protein"] == 120, me["targets"]
        assert me["training_today"] and me["energy_ready"] and me["custom_targets"]
        assert call("day")["targets"]["kcal"] == 1910
        assert call("energy_review") == {"status": "manual"}
        assert "1910" in said("/profile") and "energy:auto" in said("/energy")
        # The button in the chat and the app's "Kus calculates" both bring it back.
        e.press("energy:auto", 1, uid=uid)
        fresh = database.get_profile(conn, uid)
        assert fresh["manual_macros"] is None and kcal() == energy.estimate(fresh)["kcal"] + targets.bonus(fresh)["kcal"]
        call("nutrition_targets_set", macros=CUSTOM)
        assert call("nutrition_targets_set", macros=None)["manual"] is False
        assert kcal() == energy.estimate(fresh)["kcal"] + targets.bonus(fresh)["kcal"]
        print("ok own macros first, two ways back")

        # ---- rows from before the calculation
        person(old, **BODY)
        frozen = dict(recommended_calorie_target=calorie_target_from_profile(90, "maintain", None, 35),
                      daily_calorie_target=calorie_target_from_profile(80, "maintain", None, 35))
        raw(old, energy_manual=None, **frozen)
        assert kcal(old) == 2106, "an old weigh-in does not freeze the norm"
        call("weight_add", user=old, kg=81)
        assert kcal(old) == 2118
        raw(old, energy_manual=None, daily_calorie_target=1777)
        call("weight_add", user=old, kg=82)
        assert kcal(old) == 1777, "a typed number stays"
        assert call("nutrition_targets_set", user=old, macros=None)["manual"] is False and kcal(old) == 2130

        # ---- no height yet: nothing is invented, the screens ask for it
        person(short, **{k: v for k, v in BODY.items() if k != "height_cm"})
        raw(short, recommended_calorie_target=2408, daily_calorie_target=2408)
        assert call("me", user=short)["energy_ready"] is False
        assert call("energy_review", user=short)["status"] in ("missing", "hidden")
        assert "2408" not in said("/profile", short) and "2408" not in said("/memory", short)
        assert "2408" not in said("/today", short)
        call("nutrition_targets_set", user=short, macros=CUSTOM)
        assert call("me", user=short)["energy_ready"] is True and kcal(short) == 1910
        call("nutrition_targets_set", user=short, macros=None)
        call("profile_set", user=short, height_cm=180)
        assert call("me", user=short)["energy_ready"] is True and kcal(short) == 2106
        print("ok old rows and missing height")

        # ---- teenagers keep their own estimate; the adult formula stays away
        person(teen, age=15, sex="male", height_cm=170, weight_kg=60)
        call("profile_set", user=teen, activity_level="active")
        from lib import teen_energy
        own = teen_energy.estimate(dict(age=15, sex="male", height_cm=170, weight_kg=60, activity_level="active"))
        me, body = call("me", user=teen), call("profile_get", user=teen)
        assert me["teen_mode"] and me["estimated_energy"] == own and me["energy_ready"] is True
        assert body["energy"] is None and body["manual"] is False and body["estimated_energy"] == own
        for action in ("energy_review", "energy_decide", "nutrition_targets_set"):
            call(action, user=teen, expected=403)
        assert "Mifflin" not in said("/energy", teen) and "energy:set" not in said("/energy", teen)

        # ---- an adult whose age was never asked: the answer keeps the goal and the typed number
        person(ageless, **{**BODY, "goal": "lose"})
        raw(ageless, age=None, energy_manual=None, daily_calorie_target=1650, recommended_calorie_target=1700)
        call("profile_set", user=ageless, age=35)
        fresh = database.get_profile(conn, ageless)
        assert fresh["goal"] == "lose" and fresh["daily_calorie_target"] == 1650, fresh
        assert fresh["recommended_calorie_target"] == 1685
        print("ok teenagers and a missing age")


if __name__ == "__main__":
    main()
