"""Personal targets and meal overrides on isolated PostgreSQL, with fake model replies."""
import os

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import database, targets


def main():
    with database.get_conn() as conn:
        database.init_db(conn)
        base=m.serve(app)
        uid=e.UID
        for owner in (uid,uid+1):
            database.ensure_profile_row(conn,owner)
            database.update_profile(conn,owner,age=29,lang="uk",onboarding_step="done",
                                    weight_kg=80,goal="maintain",daily_calorie_target=2300)
        def call(action,user=uid,status=200,**kwargs):
            code,data=a.call(base,"tma "+m.init_data(user),dict(action=action,**kwargs))
            assert code==status,(action,code,data)
            return data
        custom=dict(protein=120,fat=70,carbs=200)
        assert call("nutrition_targets_set",macros=custom)["manual_macros"]==custom
        p=database.get_profile(conn,uid)
        for training in (True,False):
            tg=targets.day_targets(p,p["daily_calorie_target"],training)
            assert tg["protein"]==120 and tg["fat"]==70 and tg["carbs"]==200 and tg["calories"]==1910
            assert targets.macros_for(targets.profile_with(p,training))["calories"]==1910
        # The chat and the day score use the same numbers as the app.
        from lib import summary
        from lib.formatters import format_profile
        card=format_profile(p,locale="uk")
        assert "1910" in card and "120" in card and "2300" not in card,card
        meal=dict(calories=1910,protein_g=120,carbs_g=200,fat_g=70,fiber_g=25,ingredients="[]")
        score=summary.day_score(summary.DayData("2026-12-22",meals=[meal],water_ml=2000),targets.profile_with(p,False),
                                weight_goal=True,water_tracked=True)
        parts={x["key"]:x for x in score["parts"]}
        assert parts["calories"]["target"]==1910 and parts["protein"]["target"]==120
        n=len(e.SENT)
        e.text("/profile",uid=uid)
        assert any("1910" in str(x) for x in e.SENT[n:])
        # «Just a diary»: no norm in the chat, unless the user set their own macros.
        from lib import diary
        keep=dict(uid=uid+2)
        database.ensure_profile_row(conn,keep["uid"])
        database.update_profile(conn,keep["uid"],age=29,lang="uk",onboarding_step="done",weight_kg=80,
                                height_cm=180,sex="male",gym_per_week="0",goal="maintain",
                                daily_calorie_target=2300,recommended_calorie_target=2300)
        def shown(command):
            n=len(e.SENT)
            e.text(command,**keep)
            return str(e.SENT[n:])
        diary.set_prefs(conn,keep["uid"],purpose="lose",stage="done")
        assert "2300" in shown("/profile") and "2300" in shown("/memory")
        diary.set_prefs(conn,keep["uid"],purpose="diary")
        assert "2300" not in shown("/profile") and "2300" not in shown("/memory")
        database.update_profile(conn,keep["uid"],manual_macros='{"protein":120,"fat":70,"carbs":200}')
        assert "1910" in shown("/profile") and "1910" in shown("/memory")
        for invalid in (dict(protein=-1,fat=2,carbs=3),dict(protein=True,fat=2,carbs=3),{},dict(protein=2000,fat=70,carbs=200)):
            call("nutrition_targets_set",status=400,macros=invalid)
        assert call("profile_get",user=uid+1)["manual_macros"] is None
        call("weight_add",kg=81)
        assert call("me")["targets"]["protein"]==120
        assert call("nutrition_targets_set",macros=None)["manual_macros"] is None
        assert targets.for_today(conn,uid,database.get_profile(conn,uid))["protein"]!=120
        assert not call("me")["custom_targets"]
        call("nutrition_targets_set",macros=custom)
        assert call("me")["custom_targets"] is True
        mid=call("food_save",type="lunch",items=[dict(code="rud-sirniki",grams=150)])["ids"][0]
        nutrition=dict(kcal=420,protein=31,fat=12,carbs=47)
        result=call("meal_edit",id=mid,nutrition=nutrition)["meal"]
        assert {k:result[k] for k in nutrition}==nutrition
        call("meal_edit",user=uid+1,status=404,id=mid,nutrition=nutrition)
        call("meal_edit",status=400,id=mid,nutrition=dict(nutrition,kcal=-1))
        assert call("meal_get",id=mid)["meal"]["kcal"]==420
        # Fresh draft with ingredients, edit grams and macros atomically then confirm.
        draft=call("meal_add",text="offline soup",draft=True)["meal"]
        changed=call("meal_edit",id=draft["id"],grams=[100]*len(draft["items"]),nutrition=nutrition)["meal"]
        assert changed["kcal"]==420 and changed["protein"]==31 and changed["draft"]
        saved=call("meal_confirm",id=draft["id"])["meal"]
        assert saved["kcal"]==420 and saved["protein"]==31
        # «Add again» logs what the card shows, not the model's first numbers.
        amount=next(r for r in call("food_library")["history"] if r["id"]==saved["id"])["grams"]
        for factor in (1,2):
            again=call("food_save",type="dinner",items=[dict(id=saved["id"],grams=amount*factor)])["ids"][0]
            copy=call("meal_get",id=again)["meal"]
            assert (copy["kcal"],copy["protein"],copy["fat"],copy["carbs"])==(420*factor,31*factor,12*factor,47*factor)
            assert sum(i["grams"] for i in copy["items"])==amount*factor
            call("meal_delete",id=again)
        day=call("day",date=saved["date"])
        assert day["totals"]["kcal"]>=840
        apple = call("food_save",type="snack",items=[dict(code="fdc171688",grams=150)])["ids"][0]
        def entry():
            return next(x for x in call("day")["meals"] if x["id"] == apple)
        assert entry()["details"]["values"]["fiber"] == 3.6
        assert entry()["details"]["values"]["plant"] == 0.39
        assert not any(m["id"] == apple for m in call("day", user=uid+1)["meals"])
        call("meal_edit", id=apple, grams=[100])
        assert entry()["details"]["values"]["fiber"] == 2.4
        call("meal_edit", id=apple, nutrition=nutrition)
        assert "details" not in entry()
        call("food_save", user=uid+1,type="snack",items=[dict(code="fdc171688",grams=150)])
        # Existing adolescent mode cannot be bypassed with manual targets.
        os.environ["FEATURES"] += ",teen_mode=on"
        database.update_profile(conn,uid+1,age=16)
        call("nutrition_targets_set",user=uid+1,status=403,macros=custom)
        call("meal_edit",user=uid+1,status=403,id=mid,nutrition=nutrition)
        assert not any("details" in m for m in call("day", user=uid+1)["meals"])
        print("ok custom daily macros, reset, account isolation, saved and draft meal overrides")


if __name__=="__main__":
    main()
