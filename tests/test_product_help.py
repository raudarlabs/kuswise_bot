"""Product support stays local, never spends an AI quota or edits diary data."""

from __future__ import annotations

import pytest

from lib import app_api, product_help as guide
from lib.handlers import ask
from lib.i18n import t


@pytest.mark.parametrize(
    "origin,query,target",
    [
        ("chat", "Як записати каву?", "chat-food"),
        ("chat", "Де подивитись вчорашній обід?", "chat-history"),
        ("iphone", "Де подивитись вчорашній обід?", "edit"),
        ("tma", "Як записати каву?", "text"),
        ("chat", "Як записати воду?", "chat-water"),
        ("chat", "Как добавить фото еды?", "chat-food"),
        ("chat", "Як змінити мову?", "chat-language"),
        ("chat", "Як вивантажити свої дані?", "chat-export"),
        ("chat", "Як відкликати згоду?", "chat-consent"),
        ("chat", "Як видалити свої дані?", "chat-delete"),
        ("chat", "Як сховати калорії?", "chat-profile"),
        ("chat", "How do I change my water goal?", "chat-water"),
        ("chat", "Where are my reminders on iPhone?", "reminders"),
        ("chat", "Як змінити мову в Mini App?", "language"),
        ("chat", "Як почати нову розмову?", "chat-ask"),
        ("iphone", "How do I share my week?", "week"),
        ("iphone", "How can I connect Telegram?", "connect"),
        ("iphone", "How do I log out?", "signout"),
        ("iphone", "How do I export my data?", "export"),
        ("iphone", "How can I delete my diary entry?", "edit"),
        ("iphone", "Where can I find the camera?", "photo"),
        ("iphone", "How do I view reports?", "report"),
        ("tma", "Як додати страву за фото?", "photo"),
        ("tma", "Як додати в улюблені?", "repeat"),
        ("tma", "Как отключить автопродление?", "renewal"),
        ("tma", "Як налаштувати нагадування про воду?", "reminders"),
        ("tma", "Як видалити акаунт?", "delete"),
        ("tma", "Як змінити тон Куся?", "numbers"),
        ("tma", "Як перевірити пам’ять?", "memory"),
        ("chat", "Як це зробити?", "clarify"),
        ("chat", "Як змінити мову у застосунку?", "clarify"),
        ("chat", "What can you do?", "overview"),
        ("chat", "Як користуватися ботом?", "overview"),
        ("chat", "Як записати воду в додатку?", "clarify"),
        ("chat", "Як записати воду у Mini App?", "water"),
        ("chat", "Где найти вес на айфоне?", "weight"),
        ("chat", "Як надиктувати запис?", "chat-food"),
        ("iphone", "Як відредагувати запис?", "portion"),
        ("tma", "How can I edit a meal?", "portion"),
        ("tma", "How do I choose a dish from a restaurant menu?", "menu"),
        ("tma", "How can I change my profile photo?", "unknown"),
        ("chat", "Does KusWise have Apple Health?", "unknown"),
    ],
)
def test_guides(origin, query, target):
    result = guide.lookup(query, origin)
    assert result and result[1] == target
    for lang in ("uk", "en"):
        reply = guide.answer(None, {"lang": lang}, query, origin, lang)
        assert reply and "product_help." not in reply and "**" not in reply
        if target != "unknown":
            assert t("product_help.unknown", locale=lang) not in reply


@pytest.mark.parametrize(
    "query",
    [
        "Випив каву",
        "Десерт записав",
        "Хочу додати вечерю",
        "Can I add milk to my breakfast?",
        "Що приготувати з того, що є вдома?",
        "What can I cook with what I have?",
        "2 eggs and a cup of coffee",
        "/today",
        "What did I eat yesterday?",
        "Can I eat a snack after dinner?",
        "How do I lose weight?",
        "How much water should I drink?",
        "How do I add protein to my breakfast?",
        "How to make dinner with rice?",
        "How can I make a meal with beans?",
        "What can I add to my water?",
        "Випив склянку води",
        "На сніданок омлет і кава",
        "Як приготувати вечерю?",
        "Скільки води я випив?",
        "Скільки калорій у страві?",
        "Как похудеть?",
        "Что добавить в салат?",
        "Які страви ти пам’ятаєш?",
        "How can I log water? I have difficulty breathing",
        "x" * 1001,
    ],
)
def test_not_a_manual_request(query):
    assert guide.lookup(query, "chat") is None


def test_app_routes_before_ai_and_keeps_turns(monkeypatch):
    history = []
    monkeypatch.setattr(
        "lib.database.append_chat_message",
        lambda conn, uid, role, value: history.append((role, value)),
    )
    monkeypatch.setattr(app_api, "_spend", lambda *a: pytest.fail("paid call"))
    for via, label in [("tma", "Save card"), ("bearer", "Share card")]:
        ctx = app_api.Ctx(None, {"id": 3}, {"lang": "en"}, via)
        code, data = app_api.act_ask(ctx, {"message": "How do I share my week?"})
        assert code == 200 and label in data["reply"] and data["notes"] == []
        assert [role for role, _ in history[-2:]] == ["user", "assistant"]
        assert history[-1][1] == data["reply"]


@pytest.mark.parametrize("enabled", [True, False])
def test_ask_before_quota_and_memory(monkeypatch, enabled):
    seen = []
    monkeypatch.setattr(
        ask, "send_message", lambda uid, message, **kw: seen.append(message)
    )
    monkeypatch.setattr(ask.memory_mod, "enabled", lambda uid: enabled)
    monkeypatch.setattr(ask, "_enforce_quota", lambda *a: pytest.fail("quota spent"))
    ask.handle_ask(None, 1, 2, "How do I log water?", {"lang": "en"})
    assert len(seen) == 1 and "/water" in seen[0]


def test_without_numbers(monkeypatch):
    monkeypatch.setattr("lib.summary.hide_numbers", lambda *a: True)
    text = guide.answer(None, {}, "How do I log water?", "iphone", "en")
    assert "A few sips" in text and not any(c.isdigit() for c in text)


def test_alarm_first(monkeypatch):
    monkeypatch.setattr("lib.memory.enabled", lambda uid: True)
    ctx = app_api.Ctx(None, {"id": 2}, {"lang": "en"})
    code, res = app_api.act_ask(
        ctx, {"message": "How do I log water? I have difficulty breathing"}
    )
    assert code == 200 and res["alarm"] is True


def test_article_keys_in_both_languages():
    for group in ("tma", "iphone", "chat"):
        for topic in guide._topics:
            if topic in guide._PHONE and group != "iphone":
                continue
            if topic in guide._COMMON and group != "chat":
                continue
            if (
                group == "chat"
                and topic not in guide._CHAT
                and topic not in guide._COMMON
            ):
                continue
            key = (
                "product_help."
                + group
                + "."
                + (guide._CHAT.get(topic, topic) if group == "chat" else topic)
            )
            assert key != t(key, locale="uk") != t(key, locale="en")


@pytest.mark.parametrize("lang", ["uk", "en"])
def test_export_does_not_suggest_deletion(lang):
    export = guide.answer(None, {}, "How do I export my data?", "chat", lang)
    assert "/export" in export and "/delete" not in export and "/privacy" not in export
    consent = guide.answer(None, {}, "How do I review consent?", "chat", lang)
    assert "/privacy" in consent and "/delete" not in consent
    delete = guide.answer(None, {}, "How do I delete my account?", "chat", lang)
    assert "/delete" in delete and "/premium" in delete


def test_cross_channel_instructions():
    preview = guide.answer(None, {}, "How do I log water on my iPhone?", "chat", "en")
    assert "coming soon" in preview and "Water" in preview
    mini = guide.answer(None, {}, "How do I log water in the Mini App?", "chat", "en")
    assert "?startapp" in mini and "Water" in mini and "/water" not in mini


@pytest.mark.parametrize(
    "query, topic",
    [
        ("Кусь, я випадково двічі записала обід. Як прибрати зайве?", "edit"),
        ("Як видалити вчорашній сніданок?", "edit"),
        ("Де подивитись, що ти про мене памʼятаєш?", "memory"),
        ("Чи можу я синхронізувати кроки з Apple Health?", "unknown"),
        ("How do I connect my Apple Watch?", "unknown"),
        ("Як відмінити підписку?", "renewal"),
        ("Як відправити звіт тренеру?", "link"),
        ("Кусь, як відсканувати штрихкод?", "barcode"),
        ("Де подивитися історію харчування?", "repeat"),
        ("Я хочу сховати калорії", "numbers"),
    ],
)
def test_natural_questions(query, topic):
    assert guide.lookup(query, "iphone")[1] == topic


def test_help_uses_current_bot(monkeypatch):
    monkeypatch.setattr(guide.config, "TELEGRAM_BOT_USERNAME", "food_djini_bot")
    for question in (
        "How do I open KusWise in Telegram?",
        "How do I edit a meal?",
        "How do I create a meal plan?",
    ):
        reply = guide.answer(None, {}, question, "chat", "en")
        assert "food_djini_bot" in reply and "kuswise_bot" not in reply


@pytest.mark.parametrize("question", [
    "Які страви є в моєму щоденнику за 2026-12-19? Назви їх і, якщо дозволено моїми налаштуваннями, вкажи загальну калорійність. Нічого не домислюй.",
    "Яку просту вечерю можна приготувати за 20 хвилин для різноманіття з огляду на ті записи? Запропонуй одну страву і дай короткий рецепт.",
    "Як приготувати саме цю страву без духовки? Дай короткі кроки для сковорідки.",
    "Що видно з моїх записів за останні 7 днів?",
    "Що зʼїсти зараз з огляду на сьогоднішні записи?",
    "Що варто додати для різноманіття за моїми останніми записами?",
    "Что приготовить на ужин с учетом моих записей?",
    "What could I eat now based on today’s entries?",
    "Based on my recent entries, what could I add for variety?",
])
def test_diary_questions_reach_assistant(question):
    for surface in ("chat", "iphone", "tma"):
        assert guide.lookup(question, surface) is None


@pytest.mark.parametrize("query", [
    "На хвилинку повернімося до мого щоденника за 19 грудня 2026. Які напої там є, чи є там запропонована вечеря і яка загальна калорійність за день? Лише фактичні записи.",
    "Які напої є в моєму щоденнику за 19 грудня?",
    "Какие напитки у меня в дневнике за 19 декабря?",
    "What drinks are in my diary for December 19?",
    "What was in the diary yesterday?",
    "Покажи напої за вчора в моєму щоденнику",
    "Show me my drinks from yesterday's diary",
    "Покажи блюда за вчера в дневнике",
])
def test_diary_contents_are_not_navigation(query):
    for surface in ("chat", "iphone", "tma"):
        assert guide.lookup(query, surface) is None


@pytest.mark.parametrize("query", [
    "Де знайти щоденник?", "Как открыть дневник?", "Where is the diary?",
    "How do I go to my diary?", "Не бачу вкладку Щоденник?",
])
def test_diary_navigation_still_uses_guide(query):
    for surface in ("chat", "iphone", "tma"):
        assert guide.lookup(query, surface) == (surface, "chat-profile" if surface == "chat" else "navigate")
