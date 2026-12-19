# BotFather: что сделать владельцу (поток J)

Всё ниже — **ручные действия владельца** в BotFather и Vercel. Код их не выполняет. Сначала на **тестовом боте**, на боевом `@KusWise` — только после проверки и вашего решения.

Источник фактов о платформе: `PLATFORM_CHECKS.md` §§ 6–10. Точное расположение пунктов в интерфейсе BotFather там помечено как «не подтверждено» — названия меню могут немного отличаться.

## Файлы в этой папке

| Файл | Куда |
|---|---|
| `description_picture_640x360.png` | Картинка в пустом чате с ботом (`/setdescriptionpic`). Если поток E готовит свою к описанию бота (3.10), берите его |
| `main_app_icon_512.png` | Иконка, если BotFather попросит её для Main Mini App |
| `previews/uk/*.png`, `previews/en/*.png` | Медиа-превью Main Mini App для Mini App Store, 1080×1920, по 4 на язык (Telegram допускает до 12) |
| `make_assets.py` | Перерисовать картинки: `.venv/bin/python assets/botfather/make_assets.py` |

Превью — **черновики**, нарисованные кодом. Для витрины лучше настоящие скриншоты дашборда с тестового бота (тот же размер 1080×1920): Telegram прямо советует «качественные медиа».

## 0. Перед BotFather: переменные окружения (Vercel, сначала Preview для тестового бота)

| Переменная | Значение | Зачем |
|---|---|---|
| `VERCEL_URL` | постоянный домен, например `kuswise-bot.vercel.app` (не адрес отдельного деплоя) | Все кнопки Mini App и картинки «поделиться» строятся от него; правило домена (PLATFORM_CHECKS §10.3 п. 1) |
| `TELEGRAM_BOT_USERNAME` | имя бота без `@` | Ссылки-приглашения `t.me/<бот>?start=ref_…`, ссылка «Відкрити KusWise» в guest mode |
| `FEATURES` | добавить `growth=testers` (и `billing=testers`, если проверяете оплату) | Всё из потока J за флагом `growth` |
| `FEATURE_TESTERS` | id тестовых аккаунтов через запятую | Кому включён флаг |
| `STREAK_EMOJI_IDS` | например `1:<id>,3:<id>,7:<id>,14:<id>,30:<id>` | Эмодзи-статус серии (шаг 5). Пусто — карточка статуса в дашборде не показывается |
| `SHARE_SECRET` | необязательно, случайная строка | Ключ подписи ссылок на картинки «поделиться». Без него ключ выводится из токена бота |

После деплоя перерегистрируйте вебхук тестового бота: `scripts/set_webhook.py` (в `allowed_updates` добавлен `guest_message`).

## 1. Main Mini App (вкладка «Apps», путь в Mini App Store)

1. `@BotFather` → откройте Mini App BotFather → выберите бота → **Bot Settings → Configure Mini App** (или **Main App**) → **Enable**.
2. URL: `https://<VERCEL_URL>/api/dashboard` — **без `?lang=`**. Язык страница берёт из Telegram (`language_code` в подписанном `initData`), а у кого есть профиль — из профиля.
3. Режим запуска: рекомендую **fullsize** (дашборд рассчитан на весь экран); `compact` тоже работает.
4. **Не включайте** опцию отказа от защиты домена (Bot API 10.2). Код ей соответствует, это закреплено тестом `tests/test_stream_j.py`.
5. Проверка: в профиле бота появилась кнопка «Launch app»; ссылка `https://t.me/<бот>?startapp` открывает дашборд. Глубокие ссылки: `?startapp=streak`, `goals`, `premium`, `invite`, `history`.

## 2. Медиа-превью для Mini App Store

1. Там же, в настройках Main Mini App → **Previews / Preview media** → **Add** для языка **по умолчанию (English)** — файлы `previews/en/01…04.png`.
2. Добавьте язык **Ukrainian** и загрузите `previews/uk/01…04.png`.
3. Попадание в витрину решает Telegram; известные условия — Main Mini App + оплата звёздами внутри Mini App (сделано: кнопки Premium в дашборде вызывают `openInvoice`) + хорошие превью.

## 3. Guest mode — «@KusWise в любом чате»

1. Сначала тестовый бот: BotFather Mini App → **Bot Settings → Guest Mode → On** (по PLATFORM_CHECKS §7 то же можно сделать методом `setMySettings`).
2. Проверьте сценарии из отчёта потока J (ниже). Главный открытый вопрос — **отдаёт ли Telegram фото из чужого чата** (`getFile` по фото из `guest_message`). Если нет — бот отвечает «надішли фото мені в особисті» со ссылкой; это нормальное поведение.
3. Перед включением на боевом боте: пункт в `/privacy` (поток G/Ю) — в guest mode бот видит только сообщение с упоминанием, ничего не сохраняет, ответ виден всем в чате.

## 4. Inline-режим (только если «Поділитися в чат» не работает)

Кнопка «💬 Поділитися в чат» использует `savePreparedInlineMessage` + `shareMessage`. Если на тестовом боте сервер отвечает ошибкой подготовки сообщения — включите inline-режим: `/setinline` → выберите бота → подсказка, например `Оцінити страву`. По документации для подготовленных сообщений это не требуется, но проверить стоит.

## 5. Эмодзи-статус серии (только пользователи Telegram Premium)

1. Создайте набор кастомных эмодзи через `@Stickers` → `/newemojipack`: огонь и цифры/уровни серии (например 1, 3, 7, 14, 30 дней).
2. Узнайте `custom_emoji_id` каждого (например, `getStickerSet` по имени набора с токеном тестового бота или любым инструментом, показывающим id эмодзи).
3. Запишите в `STREAK_EMOJI_IDS` как `<дней>:<id>` через запятую. Берётся самый большой ключ, не превышающий текущую серию.
4. Статус ставится только после нажатия «Увімкнути» в дашборде и согласия в окне Telegram; живёт 48 часов и продлевается при открытии дашборда и ежедневным кроном (`share.refresh_all_emoji_statuses`, подключает поток B). Перерыв серии или отзыв согласия — статус исчезает сам.

## 6. Партнёрская программа Telegram (affiliate) — НЕ включаем

Код её не трогает. Что нужно от владельца, если решите включать:
- **Решение:** процент комиссии (‰ от звёзд, по примеру конфигурации 0,1–80%; поднимать можно, понижать — только закрыв программу) и срок (можно бессрочно). Пример: 20% → с подписки 100 ⭐ после комиссии партнёру остаётся 80 ⭐.
- **Где:** приложение Telegram → профиль бота → **Изменить → Партнёрская программа** (видно только владельцу; Bot API включить не умеет).
- **Условия:** Main Mini App (шаг 1) и оплата внутри Mini App (сделано). Начисляется ли комиссия за оплату из чата (`/premium`) — не подтверждено.
- **Совет из PLATFORM_CHECKS:** не включать в день запуска, сначала замерить маржу. Наши собственные рефералы («друг и ты получаете по 7 дней») от неё не зависят и работают уже сейчас.

## 7. Чего здесь нет

- Описание и «about» бота (3.10) — поток E.
- Меню-кнопка: остаётся как есть (`set_chat_menu_button` с `?lang=`); Main Mini App — отдельная настройка и меню-кнопку не заменяет.

---

## Тексты описания бота (поток E, пункт 3.10)


Prepared by stream E, **not applied**. Changing the live bot's description is
an owner action (WORKSTREAMS.md rule 8).

| File | Bot API method / BotFather command | Limit |
|---|---|---|
| `description_uk.txt`, `description_en.txt` | `setMyDescription` / `/setdescription` — shown in an empty chat before /start | 512 chars |
| `short_description_uk.txt`, `short_description_en.txt` | `setMyShortDescription` / `/setabouttext` — profile "About" and share card | 120 chars |

Language: Ukrainian is the default (no `language_code`), English goes with
`language_code=en`. Strip the trailing newline when sending.
`tests/test_stream_e.py` checks the limits.

Applying with the Bot API (owner, test bot first):

```bash
TOKEN=...   # the bot's token
curl -sS "https://api.telegram.org/bot$TOKEN/setMyDescription" \
  --data-urlencode "description@description_uk.txt"
curl -sS "https://api.telegram.org/bot$TOKEN/setMyDescription" \
  --data-urlencode "description@description_en.txt" -d language_code=en
curl -sS "https://api.telegram.org/bot$TOKEN/setMyShortDescription" \
  --data-urlencode "short_description@short_description_uk.txt"
curl -sS "https://api.telegram.org/bot$TOKEN/setMyShortDescription" \
  --data-urlencode "short_description@short_description_en.txt" -d language_code=en
```

The command menu (8 commands) is set per chat by the bot itself for
`diary_v2` users; the bot-wide default menu switches when `diary_v2=on`
and `scripts/setup_bot_commands.py` is re-run.
