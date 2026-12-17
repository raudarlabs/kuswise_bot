"""Training days, the "lose" norm from the target weight, the shorter survey
(owner request, 2026-12-17). See lib/targets.py and lib/handlers/training.py.
"""
from __future__ import annotations

import pytest

from lib import config, diary, formatters, i18n, privacy, targets
from lib.handlers import training as th

UID = 4242


# ---------- fakes ----------

class _Store:
    """In-memory ``training_prefs`` / ``training_marks``."""

    def __init__(self):
        self.days: dict[int, str] = {}
        self.marks: dict[tuple[int, str], bool] = {}


class _Cur:
    def __init__(self, store):
        self.store, self.rows = store, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("SELECT days FROM training_prefs"):
            v = self.store.days.get(params[0])
            self.rows = [(v,)] if v is not None else []
        elif s.startswith("INSERT INTO training_prefs"):
            self.store.days[params[0]] = params[1]
        elif s.startswith("SELECT trained FROM training_marks"):
            v = self.store.marks.get((params[0], params[1]))
            self.rows = [(v,)] if v is not None else []
        elif s.startswith("SELECT date, trained FROM training_marks"):
            since = params[1] if len(params) > 1 else ""
            self.rows = [(d, t) for (u, d), t in self.store.marks.items() if u == params[0] and d >= since]
        elif s.startswith("INSERT INTO training_marks"):
            self.store.marks[(params[0], params[1])] = params[2]
        else:
            raise AssertionError(f"unexpected SQL: {s}")

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _Conn:
    def __init__(self):
        self.store = _Store()
        self.commits = 0

    def cursor(self):
        return _Cur(self.store)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


@pytest.fixture
def bot(monkeypatch):
    out = {"sent": [], "toasts": [], "markups": [], "profile": {
        "user_id": UID, "lang": "uk", "weight_kg": 75.0, "goal": "maintain",
        "daily_calorie_target": 2000, "age": 30, "height_cm": None}, "states": []}

    def send_message(chat_id, text, reply_markup=None):
        out["sent"].append({"text": text, "markup": reply_markup})
        return {"ok": True, "result": {"message_id": 1}}

    def update_profile(conn, user_id, **fields):
        out["profile"].update(fields)

    def set_awaiting(conn, user_id, state):
        out["states"].append(state)
        out["profile"]["awaiting_input_type"] = state

    monkeypatch.setattr(th, "send_message", send_message)
    monkeypatch.setattr(th, "answer_callback_query", lambda cb_id, text=None: out["toasts"].append(text))
    monkeypatch.setattr(th, "edit_message_reply_markup", lambda c, m, kb: out["markups"].append(kb))
    monkeypatch.setattr(th, "get_profile", lambda conn, uid: dict(out["profile"]))
    monkeypatch.setattr(th, "update_profile", update_profile)
    monkeypatch.setattr(th, "set_awaiting_input", set_awaiting)
    return out


def _cb(data, markup=None):
    return {"id": "c1", "from": {"id": UID, "first_name": "T"}, "data": data,
            "message": {"message_id": 7, "chat": {"id": UID}, "reply_markup": markup or {}}}


# ---------- the "lose" norm is based on the target weight ----------

def test_lose_norm_uses_target_weight():
    assert config.calorie_target_from_profile(120, "lose") == 3024
    assert config.calorie_target_from_profile(120, "lose", 90) == 2268
    # a target that is not below the current weight is ignored
    assert config.calorie_target_from_profile(80, "lose", 85) == config.calorie_target_from_profile(80, "lose")
    # other goals keep the current weight
    assert config.calorie_target_from_profile(60, "gain", 70) == config.calorie_target_from_profile(60, "gain")
    assert config.calorie_target_from_profile(80, "maintain", 70) == config.calorie_target_from_profile(80, "maintain")
    m = config.macro_gram_targets_from_profile(120, "lose", 90)
    assert m["protein"] == round(90 * config.MACRO_PER_KG["lose"]["protein"])


def test_every_norm_recalculation_passes_the_target_weight():
    """Source-grep guard: a call without the target weight silently brings
    back the old, too high "lose" norm."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    bad = []
    for path in list((root / "lib").rglob("*.py")) + list((root / "api").glob("*.py")):
        if path.name in ("config.py",):
            continue
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"(?:calorie_target_from_profile|macro_gram_targets_from_profile)\(", src):
            depth, i = 1, m.end()
            while depth and i < len(src):
                depth += {"(": 1, ")": -1}.get(src[i], 0)
                i += 1
            call = src[m.start():i]
            line = src.count("\n", 0, m.start()) + 1
            prefix = src[src.rfind("\n", 0, m.start()) + 1:m.start()]
            if prefix.strip().startswith(("def ", "#")) or "import" in prefix:
                continue
            # maintain-only call sites and goal changes (the target is cleared there)
            if "target_weight" in call or "tw)" in call:
                continue
            bad.append(f"{path.relative_to(root)}:{line}: {call[:70]}")
    allowed = ("lib/handlers/onboarding.py", "lib/handlers/profile.py")  # goal just chosen, target reset
    assert [b for b in bad if not b.startswith(allowed)] == []


# ---------- training days ----------

def test_parse_and_format_days():
    assert targets.parse_days("0,2,4") == {0, 2, 4}
    assert targets.parse_days(" 6 , x, 9,") == {6}
    assert targets.parse_days(None) == set()
    assert targets.format_days({4, 0, 2, 7}) == "0,2,4"


def test_is_training_day_weekday_and_override():
    monday, tuesday = "2026-12-14", "2026-12-15"
    assert targets.is_training_day({0}, monday) is True
    assert targets.is_training_day({0}, tuesday) is False
    assert targets.is_training_day({0}, monday, mark=False) is False   # "no training today"
    assert targets.is_training_day(set(), tuesday, mark=True) is True   # "training today"
    assert targets.is_training_day({0}, "garbage") is False


def test_bonus_scales_with_weight_and_goes_to_carbs():
    b = targets.bonus({"weight_kg": 75})
    assert b == {"kcal": 300, "carbs": 60, "protein": 15}
    assert targets.bonus({"weight_kg": 50})["kcal"] == 200
    assert targets.bonus({})["kcal"] > 0   # unknown weight falls back to the clamp default


def test_day_targets_add_the_bonus_only_on_training_days():
    p = {"weight_kg": 75, "goal": "maintain", "daily_calorie_target": 2000}
    rest = targets.day_targets(p, 2000, training=False)
    train = targets.day_targets(p, 2000, training=True)
    assert rest["calories"] == 2000 and rest["bonus_kcal"] == 0 and rest["training"] is False
    assert train["calories"] == 2300 and train["bonus_kcal"] == 300
    assert train["carbs"] == rest["carbs"] + 60 and train["protein"] == rest["protein"] + 15
    assert train["fat"] == rest["fat"]
    # no norm at all: nothing to add to
    assert targets.day_targets({}, None, training=True)["calories"] == 0


def test_for_day_reads_days_and_marks():
    conn = _Conn()
    p = {"weight_kg": 75, "goal": "maintain", "daily_calorie_target": 2000}
    targets.set_days(conn, UID, {0, 2})
    assert targets.get_days(conn, UID) == {0, 2}
    assert targets.for_day(conn, UID, p, "2026-12-14")["calories"] == 2300   # Monday
    assert targets.for_day(conn, UID, p, "2026-12-15")["calories"] == 2000   # Tuesday
    targets.set_mark(conn, UID, "2026-12-15", True)
    targets.set_mark(conn, UID, "2026-12-14", False)
    assert targets.for_day(conn, UID, p, "2026-12-15")["calories"] == 2300
    assert targets.for_day(conn, UID, p, "2026-12-14")["calories"] == 2000
    by_day = targets.profiles_by_day(conn, UID, p, ["2026-12-14", "2026-12-15", "2026-12-16"])
    assert [by_day[d]["daily_calorie_target"] for d in sorted(by_day)] == [2000, 2300, 2300]
    assert by_day["2026-12-15"]["training_day"] is True and "training_day" not in by_day["2026-12-14"]
    assert p["daily_calorie_target"] == 2000   # the caller's profile is never touched


def test_for_day_never_raises_on_db_errors():
    class Broken:
        def cursor(self):
            raise RuntimeError("db down")

        def rollback(self):
            pass
    p = {"weight_kg": 75, "goal": "maintain", "daily_calorie_target": 2000}
    assert targets.for_day(Broken(), UID, p, "2026-12-14")["calories"] == 2000
    assert targets.today_calories(Broken(), UID, p) == 2000
    assert targets.today_calories(Broken(), UID, {}) == 2000
    assert targets.profile_for_day(Broken(), UID, p, "2026-12-14") == p


# ---------- handler ----------

def test_weekday_picker_toggles_and_saves(bot):
    conn = _Conn()
    th.ask_days(conn, UID, UID, "uk", "p", bot["profile"])
    kb = bot["sent"][-1]["markup"]["inline_keyboard"]
    assert [b["callback_data"] for row in kb for b in row] == (
        [f"trn:d:{d}:p" for d in range(7)] + ["trn:ok:p"])
    assert "300" in bot["sent"][-1]["text"]
    th.handle_callback(conn, _cb("trn:d:0:p"))
    th.handle_callback(conn, _cb("trn:d:2:p"))
    th.handle_callback(conn, _cb("trn:d:4:p"))
    th.handle_callback(conn, _cb("trn:d:4:p"))        # tap again = off
    assert targets.get_days(conn, UID) == {0, 2}
    assert bot["markups"][-1]["inline_keyboard"][0][0]["text"].startswith("✅")
    th.handle_callback(conn, _cb("trn:ok:p"))
    assert bot["profile"]["gym_per_week"] == "1-2"   # the old column stays meaningful
    assert "Пн, Ср" in bot["sent"][-1]["text"]  # noqa: i18n
    assert bot["markups"][-1] == {"inline_keyboard": []}


def test_picker_keeps_the_skip_row_in_onboarding(bot):
    conn = _Conn()
    skip = [{"text": "skip", "callback_data": "onb:v2:skip"}]
    th.ask_days(conn, UID, UID, "uk", "o", extra_rows=[skip])
    markup = bot["sent"][-1]["markup"]
    assert markup["inline_keyboard"][-1] == skip
    th.handle_callback(conn, _cb("trn:d:1:o", markup))
    assert bot["markups"][-1]["inline_keyboard"][-1] == skip
    assert bot["markups"][-1]["inline_keyboard"][-2][0]["callback_data"] == "trn:ok:o"


def test_done_in_onboarding_continues_the_questions(bot, monkeypatch):
    conn = _Conn()
    called = []
    from lib.handlers import diary as dh
    monkeypatch.setattr(dh, "_continue_questions", lambda *a: called.append(a))
    th.handle_callback(conn, _cb("trn:ok:o"))
    assert called and bot["profile"]["gym_per_week"] == "0"
    # "days" counts as answered once the picker was closed, even with no days
    assert "days" in diary.answered_questions(bot["profile"])


def test_today_button_flips_the_day(bot):
    conn = _Conn()
    day = "2026-12-15"
    row = th.today_row(conn, UID, bot["profile"], day, "uk")
    assert row[0]["callback_data"] == f"trn:t:{day}:1"
    other = [{"text": "x", "callback_data": "meal_del:1"}]
    th.handle_callback(conn, _cb(f"trn:t:{day}:1", {"inline_keyboard": [other, row]}))
    assert targets.get_mark(conn, UID, day) is True
    new_rows = bot["markups"][-1]["inline_keyboard"]
    assert new_rows[0] == other and new_rows[1][0]["callback_data"] == f"trn:t:{day}:0"
    assert "2300" in bot["sent"][-1]["text"] and "+300" in bot["sent"][-1]["text"]
    th.handle_callback(conn, _cb(f"trn:t:{day}:0", {"inline_keyboard": new_rows}))
    assert targets.get_mark(conn, UID, day) is False
    assert "2000" in bot["sent"][-1]["text"]


def test_bad_callbacks_are_refused(bot):
    conn = _Conn()
    for data in ("trn:d:9:p", "trn:t:2026-13:1", "trn:t:2026-12-15:7", "trn:zzz"):
        th.handle_callback(conn, _cb(data))
    assert conn.store.days == {} and conn.store.marks == {}


# ---------- height is asked only for the direct tone ----------

def test_survey_no_longer_asks_height_or_weekly_count():
    for purpose, questions in diary.QUESTIONS.items():
        assert "height" not in questions and "gym" not in questions, purpose
        assert "age" not in questions and "target" not in questions, purpose
    assert diary.QUESTIONS["train"] == ("sex", "weight", "days")
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "lib/handlers/onboarding.py").read_text(encoding="utf-8")
    assert 'weight_kg=w, onboarding_step="awaiting_goal"' in src
    assert 'weight_kg=w, onboarding_step="awaiting_height"' not in src
    assert 'sex=sex, onboarding_step="awaiting_weight"' in src
    # the goal callback finishes the survey for every goal (no target-weight stop)
    goal_block = src.split('if data.startswith("onb:goal:"):', 1)[1].split("\n    if data", 1)[0]
    assert 'onboarding_step="awaiting_target_weight"' not in goal_block
    assert 'onboarding_step="done"' in goal_block
    for lang in ("uk", "en"):
        assert i18n.t("onboarding.ask_sex", locale=lang).startswith("1/3")
        assert i18n.t("onboarding.ask_weight", locale=lang).startswith("2/3")
        assert i18n.t("onboarding.ask_goal", locale=lang).startswith("3/3")


def test_direct_tone_is_offered_without_age_and_hidden_for_minors():
    from lib import tone as tone_mod
    assert tone_mod.direct_offerable({"age": None}) is True       # asked on pick
    assert tone_mod.direct_offerable({"age": 17}) is False
    assert tone_mod.direct_offerable({"age": 30, "weight_kg": 45, "height_cm": 180}) is False
    assert tone_mod.direct_allowed({"age": None}) is False        # never applied unchecked
    assert tone_mod.DIRECT in tone_mod.allowed_tones({"age": None})
    assert tone_mod.DIRECT not in tone_mod.allowed_tones({"age": 16})


def test_direct_tone_asks_age_then_height(bot, monkeypatch):
    from lib import tone as tone_mod
    bot["profile"]["age"] = None
    recomputed = []
    monkeypatch.setattr(targets, "recompute_norm", lambda conn, uid, p: recomputed.append(p.get("age")))
    saved = []
    monkeypatch.setattr(tone_mod, "set_tone", lambda conn, uid, tone: saved.append(tone))
    assert th.missing_for_direct(bot["profile"]) == "age"
    th.ask_for_direct(None, UID, UID, bot["profile"])
    assert bot["profile"]["awaiting_input_type"] == "tone_age"
    assert th.on_text(None, UID, UID, "35 років", dict(bot["profile"])) is True  # noqa: i18n
    assert bot["profile"]["age"] == 35 and recomputed == [35]
    assert bot["profile"]["awaiting_input_type"] == "tone_height" and not saved   # height is next
    assert th.on_text(None, UID, UID, "180", dict(bot["profile"])) is True
    assert saved == [tone_mod.DIRECT]


def test_direct_tone_refused_under_18(bot, monkeypatch):
    from lib import tone as tone_mod
    bot["profile"].update(age=None, awaiting_input_type="tone_age")
    monkeypatch.setattr(targets, "recompute_norm", lambda *a: None)
    saved = []
    monkeypatch.setattr(tone_mod, "set_tone", lambda conn, uid, tone: saved.append(tone))
    assert th.on_text(None, UID, UID, "16", dict(bot["profile"])) is True
    assert saved == [] and bot["profile"]["awaiting_input_type"] is None
    assert i18n.t("tone.direct_unavailable", locale="uk") in bot["sent"][-1]["text"]


def test_direct_tone_asks_height_once_then_applies(bot, monkeypatch):
    from lib import tone as tone_mod
    assert th.missing_for_direct(bot["profile"]) == "height"
    assert th.missing_for_direct({"age": 30, "weight_kg": 70, "height_cm": 170}) is None
    assert th.missing_for_direct({"age": 30}) is None      # no weight: no BMI to check
    th.ask_for_direct(None, UID, UID, bot["profile"])
    assert bot["profile"]["awaiting_input_type"] == "tone_height"
    saved = []
    monkeypatch.setattr(tone_mod, "set_tone", lambda conn, uid, tone: saved.append(tone))
    # out of range: stays in the question
    assert th.on_text(None, UID, UID, "17", dict(bot["profile"])) is True
    assert bot["profile"]["awaiting_input_type"] == "tone_height" and not saved
    assert th.on_text(None, UID, UID, "172 см", dict(bot["profile"])) is True  # noqa: i18n
    assert bot["profile"]["height_cm"] == 172 and saved == [tone_mod.DIRECT]
    assert bot["profile"]["awaiting_input_type"] is None


def test_direct_tone_refused_for_low_bmi(bot, monkeypatch):
    from lib import tone as tone_mod
    bot["profile"].update(weight_kg=45.0, awaiting_input_type="tone_height")
    saved = []
    monkeypatch.setattr(tone_mod, "set_tone", lambda conn, uid, tone: saved.append(tone))
    assert th.on_text(None, UID, UID, "180", dict(bot["profile"])) is True
    assert saved == [] and i18n.t("tone.direct_unavailable", locale="uk") in bot["sent"][-1]["text"]


def test_height_question_never_traps_a_typed_meal(bot):
    """Scar 5.10: any text that is not a number abandons the question."""
    bot["profile"]["awaiting_input_type"] = "tone_height"
    p = dict(bot["profile"])
    assert th.on_text(None, UID, UID, "гречка з котлетою", p) is False  # noqa: i18n
    assert bot["states"][-1] is None and p["awaiting_input_type"] is None
    assert th.on_text(None, UID, UID, "/today", {"awaiting_input_type": "tone_height"}) is False
    assert th.on_text(None, UID, UID, "172", {"awaiting_input_type": None}) is False


# ---------- display ----------

def test_today_card_shows_the_training_norm():
    p = {"lang": "uk", "weight_kg": 75, "goal": "maintain", "daily_calorie_target": 2000}
    log = {"calories": 500, "protein": 30, "carbs": 60, "fat": 10, "meal_count": 1}
    rest = formatters.format_today_progress(log, 2000, "T", profile=p,
                                            day_targets=targets.day_targets(p, 2000, False))
    train = formatters.format_today_progress(log, 2000, "T", profile=p,
                                             day_targets=targets.day_targets(p, 2000, True))
    assert "2300" in train and "2300" not in rest
    assert i18n.t("training.today_line", locale="uk", kcal=300) in train
    assert i18n.t("training.today_line", locale="uk", kcal=300) not in rest
    # without day_targets the card is what it was
    assert "2000" in formatters.format_today_progress(log, 2000, "T", profile=p)


def test_profile_card_shows_days_and_hides_empty_gym():
    p = {"lang": "uk", "sex": "male", "weight_kg": 75, "goal": "maintain", "daily_calorie_target": 2000}
    with_days = formatters.format_profile(p, locale="uk", training_days={0, 4})
    assert "Пн, Пт" in with_days  # noqa: i18n
    none = formatters.format_profile(p, locale="uk", training_days=set())
    assert i18n.t("training.no_days", locale="uk") in none
    legacy = formatters.format_profile(p, locale="uk")
    assert "🏋️" not in legacy          # no gym answer, no training info: no line


def test_assistant_prompt_mentions_training_day_and_skips_missing_height():
    line = config.profile_summary_line({"age": 30, "sex": "male", "weight_kg": 75, "goal": "lose"})
    assert " cm" not in line and "TRAINING DAY" not in line
    line = config.profile_summary_line({"age": 30, "sex": "male", "weight_kg": 75, "height_cm": 180,
                                        "goal": "lose", "training_day": True})
    assert "180 cm" in line and "TRAINING DAY" in line


# ---------- wiring ----------

def test_training_tables_are_registered_and_migrated():
    assert privacy.USER_TABLES["training_prefs"] == "user_id"
    assert privacy.USER_TABLES["training_marks"] == "user_id"
    from lib.migrations import RANGES, discover
    lo, hi = RANGES["foundation"]
    assert any(n == "m010_training" and lo <= i <= hi for i, n in discover())


def test_router_and_states_are_wired():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    webhook = (root / "api/webhook.py").read_text(encoding="utf-8")
    assert "data.startswith(training_handlers.PREFIX)" in webhook
    # the callback must be reachable before the "profile complete" gate
    assert webhook.index("training_handlers.PREFIX") < webhook.index("# Everything below requires a completed profile.")
    assert webhook.index("training_handlers.on_text(") < webhook.index("diary_handlers.on_text(")
    from lib.handlers import common
    assert set(th.TONE_STATES) <= set(common._TEXT_INPUT_STATES)
    dashboard = (root / "api/dashboard.py").read_text(encoding="utf-8")
    assert dashboard.count("targetsFor(blob.date)") == 3 and '"training":' in dashboard


def test_training_strings_exist_in_both_languages():
    import json
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "lib/i18n"
    uk = json.loads((root / "uk/training.json").read_text(encoding="utf-8"))
    en = json.loads((root / "en/training.json").read_text(encoding="utf-8"))
    assert set(uk) == set(en) and all(k.startswith("training.") for k in uk)
    for key in uk:
        assert i18n.t(key, locale="uk", kcal=1, total=2, days="x") != key


# ---------- age in the norm ----------

def test_age_factor_shape():
    assert config.age_factor(None) == 1.0 and config.age_factor("x") == 1.0
    assert config.age_factor(18) == 1.0 and config.age_factor(30) == 1.0
    assert config.age_factor(40) == pytest.approx(0.97)
    assert config.age_factor(50) == pytest.approx(0.94)
    assert config.age_factor(70) == pytest.approx(0.88)
    assert config.age_factor(95) == 0.88            # floor


def test_age_lowers_carbs_and_fat_but_not_protein():
    young = config.macro_gram_targets_from_profile(80, "maintain", age=25)
    older = config.macro_gram_targets_from_profile(80, "maintain", age=60)
    assert older["protein"] == young["protein"]
    assert older["carbs"] < young["carbs"] and older["fat"] < young["fat"]
    assert config.calorie_target_from_profile(80, "maintain") == config.calorie_target_from_profile(80, "maintain", age=25)
    assert config.calorie_target_from_profile(80, "maintain", age=60) == 2254   # 2408 without the age
    # the fat floor still holds for light users
    assert config.macro_gram_targets_from_profile(40, "lose", age=80)["fat"] == config.MIN_FAT_G


def test_recompute_norm_respects_a_custom_number(monkeypatch):
    import lib.database as db
    writes = []
    monkeypatch.setattr(db, "update_profile", lambda conn, uid, **f: writes.append(f))
    p = {"weight_kg": 80, "goal": "maintain", "age": 60,
         "recommended_calorie_target": 2408, "daily_calorie_target": 2408}
    assert targets.recompute_norm(None, UID, p) == 2254
    assert writes[-1] == {"recommended_calorie_target": 2254, "daily_calorie_target": 2254}
    p["daily_calorie_target"] = 1800                  # the user's own number
    targets.recompute_norm(None, UID, p)
    assert writes[-1] == {"recommended_calorie_target": 2254}
    assert targets.recompute_norm(None, UID, {"goal": "lose"}) is None
