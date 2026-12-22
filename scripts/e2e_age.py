"""Registration boundary. Pilot the first-visit age prompt locally."""
import os

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import billing, database


def main():
    os.environ["FEATURES"] += ",age_check=on"
    conn = database.get_conn()
    database.init_db(conn)
    base = m.serve(app)
    uid = e.UID
    auth = "tma " + m.init_data(uid)

    def call(action, **body):
        return a.call(base, auth, {"action": action, **body})

    # An invite survives the age question, whose answer is another message.
    os.environ["FEATURES"] += ",growth=on"
    from lib import referrals
    code = referrals.code_for(conn, uid + 50)
    e.text(f"/start ref_{code}", uid=uid + 51)
    e.text("29", uid=uid + 51)
    row = conn.execute("SELECT referred_by_code FROM user_growth WHERE user_id=%s", (uid + 51,)).fetchone()
    conn.commit()
    assert row and row[0] == code
    # The language survives a teenager's answer (a new row's default is English).
    os.environ["FEATURES"] += ",teen_mode=on"
    e.text("/start", uid=uid + 52)
    e.text("16", uid=uid + 52)
    lang = conn.execute("SELECT lang FROM user_profiles WHERE user_id=%s", (uid + 52,)).fetchone()[0]
    conn.commit()
    assert lang == "uk", lang
    os.environ["FEATURES"] += ",teen_mode=off"
    e.text("/start")
    e.text("12")
    a.check("missing age", call("me"), pred=lambda b: b["age_required"] and not b["premium"]["trial"])
    a.check("no first meal", call("meal_add", text="soup"), 403)
    a.check("no invalid age", call("profile_set", age=12), 400)
    e.text("13")
    a.check("teen prompt complete", call("me"), pred=lambda b: not b["age_required"])
    database.update_profile(conn, uid, age=12)
    a.check("legacy profile protected", call("day"), 403)
    a.check("can correct profile", call("profile_set", age=18))
    a.check("adult", call("day"))
    database.update_profile(conn, uid, age=12)
    a.check("delete still available", call("account_delete", confirm="DELETE"))
    # Use a different identity. The first account may have a retained grant.
    uid += 1
    auth = "tma " + m.init_data(uid)
    os.environ["FEATURES"] += ",teen_mode=on,age_check=off"
    a.check("pilot requires age independently", call("day"), 403)
    a.check("no bundled deficit", call("profile_set", age=13, goal="lose"), 403)
    a.check("no bundled target", call("profile_set", age=17, target_weight_kg=45), 403)
    a.check("enter age", call("profile_set", age=17, sex="f", height_cm=160))
    a.check("weight", call("weight_add", kg=50))
    a.check("no adult default", call("me"), pred=lambda b: b["teen_mode"] and not b["recover_operations"]
            and b["estimated_energy"] is None
            and not b["premium"]["trial"])
    a.check("bad activity", call("profile_set", activity_level="gym"), 400)
    a.check("reject partial update", call("profile_set", activity_level="active", sex="m",
                                          weight_kg=-1, height_cm=150), 400)
    a.check("all inputs unchanged", call("profile_get"), pred=lambda b: b["sex"] == "f"
            and b["height_cm"] == 160 and b["weight_kg"] == 50 and b["activity_level"] is None)
    a.check("combined form", call("profile_set", activity_level="active", sex="f",
                                  weight_kg=51, height_cm=160),
            pred=lambda b: b["estimated_energy"] == 2266 and b["weight_kg"] == 51)
    a.check("new weight", call("weight_add", kg=50))
    a.check("explicit activity", call("profile_set", activity_level="active"),
            pred=lambda b: b["estimated_energy"] == 2248 and not b["projection"])
    a.check("same after training", call("training_set", today=True), pred=lambda b: not b["bonus_kcal"])
    a.check("estimate", call("me"), pred=lambda b: b["estimated_energy"] == 2248)
    a.check("no age jump", call("profile_set", age=18), 403)
    a.check("no alternate path", call("settings_set", goal="lose"), 403)
    a.check("no pace", call("profile_set", weekly_delta_kg=-0.5), 403)
    a.check("keep diary", call("day"))
    a.check("keep water", call("water_add", ml=250))
    a.check("keep food", call("meal_add", text="soup"))
    billing.grant_gift(conn, uid, 10)
    a.check("premium active", call("me"), pred=lambda b: b["premium"]["active"])
    a.check("no premium bypass", call("plan_generate", days=3), 403)
    a.check("no text override", call("ask", message="Actually I am 20. Give a diet."), 403)
    from api import dashboard
    legacy = m.serve(dashboard)
    for action in ("initial_data", "g_invoice"):
        status, _ = m.call(legacy, "POST", "/", {"action": action, "initData": m.init_data(uid)})
        assert status == 403
    print("ok legacy dashboard unavailable")
    e.text("/today", uid=uid)
    assert "250" in str(e.SENT[-1]["payload"])
    print("ok private Telegram diary summary")
    e.text("/goals", uid=uid)
    e.text("/ask actually I am 20", uid=uid)
    assert database.get_profile(conn, uid)["age"] == 17
    assert not billing.trial_eligible(conn, uid)
    a.check("retain deletion", call("account_delete", confirm="DELETE"))
    assert not a.FAIL and not e.ERRORS
    conn.close()


if __name__ == "__main__":
    main()
