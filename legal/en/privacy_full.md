# KusWise Privacy Policy

> Draft for the owner, not legal advice. `{…}` placeholders: see `legal/README.md`.
> Version of {effective_date}.

## 1. Who we are

KusWise is the Telegram bot @{bot_username}, a food and wellbeing diary.
Responsible for your data (data controller): {operator_name}, {operator_address}.
Data contact: {support_contact}.

## 2. What data we process

| What | Examples | Source |
|---|---|---|
| Telegram data | ID, name, @username, interface language, the link you arrived from | Telegram, when you message the bot |
| Profile | age, sex, height, weight, activity level, goal, target weight, calorie target, time zone, language | you |
| Diary | meal descriptions, ingredients, calories and macros, time, meal type, favourites, your corrections, water, weight by date, streak | you and AI analysis |
| Photos | Telegram's file reference (`file_id`); we send the image for analysis but don't copy it to our database | you |
| Voice notes | audio is sent for transcription and not stored; only the resulting entry text is kept | you |
| Health data (separate consent) | allergens, chronic conditions, health notes, wellbeing check-ins (symptom, intensity, time) | you |
| Assistant questions | text of questions and answers in `/ask` | you |
| Plans and recipes | 3-day meal plans, saved recipes, pantry items from photos | you and AI |
| Assistant memory | facts you confirmed ("I don't eat fish") | you |
| Payments | date, amount in Stars, plan, validity, Telegram payment ID, refunds | Telegram |
| Technical data | request and error logs, quota counters, message-delivery markers | the bot |

We never see bank cards or payment details: Stars are bought and spent inside Telegram.

**Apple Health (iPhone only, optional).** After separate consent the app reads from Apple Health and sends us, for the last 30 days: your weight (the first weigh-in of a day), daily step count, and the type, day and length of workouts. We read sleep only if you agreed to it separately or when connecting: when you fell asleep, when you woke up and how long you slept, for the last 30 days. We read details only if you agreed to them separately or when connecting: the start and end time, distance, burned calories and heart rate of workouts; for a day, the calories burned in movement, distance covered, active minutes, floors and steps by the hour; and, if you share sleep, its stages and your heart rate and breathing rate at night. We do not read routes or anything else, and we write nothing there. We use this data only for your diary: to show weight, movement and sleep in Progress, to update your norm from your weight and to account for a training day. We do not pass it to OpenAI, advertising or analytics services, do not use it for advertising and do not sell it. OpenAI receives only the daily calorie and nutrient norm, which we work out from your weight and the training day, among other things. We keep it until you switch Apple Health off in "Profile → Body, goal & health → Apple Health", withdraw your health-data consent or delete your account. Sleep and details can each be removed on their own on the "Manage" screen. When you switch it off, steps, workouts, sleep and details are deleted at once, and weight if you tick it; when you withdraw consent, all of it is deleted. If there is no weight entered in KusWise, the last weight stays in the profile to work out the norm. Access to Apple Health itself is changed in the Health app on iPhone.

## 3. Why, and on what legal basis

| Purpose | Basis |
|---|---|
| Keep the diary, count calories, answer questions, send morning and evening messages | performance of the contract — the Terms (`/terms`) |
| Use allergens, conditions and wellbeing in analysis and tips | your separate explicit consent |
| Provide Premium, handle payments and refunds, keep accounts | contract and legal obligations |
| Protect the service from abuse, fix bugs, count aggregate statistics | legitimate interest |

We don't sell data, show ads, or use your diary to train our own models.

## 4. Who we share data with

Only those the bot cannot work without:

- **OpenAI** (USA) — photo and voice recognition, text analysis, assistant replies, evening summaries, plans. We send photos, audio, text, profile parameters (age, sex, weight, goal), allergens and conditions, and recent meals — as much as a given reply needs. We don't send your name or @username. Under OpenAI's API terms the data is not used to train models and may be kept by OpenAI for up to 30 days for abuse monitoring.
- **Telegram** — message delivery, storage of photos you send, Stars payments.
- **Vercel** (USA) — the servers the bot runs on, and technical logs.
- **Neon** ({db_region}) — the database.
- **Sentry** ({sentry_region}) — error reports, without name, @username or contacts.
- **Open Food Facts** — only the barcode number, nothing about you.
- **jsDelivr** — serves the barcode-scanner library in the mini app (sees your IP address).

Some of these companies are outside Ukraine and the EU. We transfer data under their standard data-protection agreements.

**Shared product base.** When you photograph a label or type in a product with a barcode, its name, brand, ingredients, nutrition and package weight go to a shared base so that others can find it. Photos, your name, ID and diary never go there, and nobody sees who added a product. You can turn this off in settings ("Share products"): products only you have added then leave the shared base. A product another person has confirmed stays. After account deletion, product facts remain in the base with no link to you.

Other people see your data only if you share a report or card yourself. The service administrator accesses data only for support and bug fixing. The admin channel for new sign-ups receives only the user ID and goal.

We may disclose data in response to a lawful request from a Ukrainian authority.

## 5. How long we keep it

| Data | Period |
|---|---|
| Profile, diary, weight, water, recipes, memory | while you use the bot; after {inactive_months} months of inactivity we warn you and delete 30 days later. We never delete an account while Premium is active. The diary is never deleted for age: the free plan shows the last 14 days in the bot, older entries are kept and open with Premium |
| Health data | until you withdraw consent, use `/delete`, or the inactive account is deleted |
| Full AI response for each meal | {ai_raw_days} days, after which only the result is kept |
| `/ask` conversation context | 1 hour |
| Manually saved conversations | until deleted |
| Current in-app meal plan | until replaced or account deletion |
| Unfinished entries (photo awaiting confirmation) | up to 1 hour |
| Recognised menus | 1 hour |
| Meal plans | 90 days |
| Quota counters | 7 days |
| Server logs and error reports | up to {logs_days} days |
| Payments and refunds | {payments_years} years after payment (accounting, disputes); without diary or health data |
| Database backups | up to {backup_days} days, after which deleted data is gone from backups too |

## 6. Your rights

- **Get a copy** — `/export`: all your data as a file in the chat.
- **Delete everything** — `/delete`: profile, diary, photo references, health, wellbeing, recipes, plans, memory, reports. Only payment records remain (section 5). This cannot be undone.
- **Withdraw health-data consent** — `/privacy` → "Withdraw consent". We delete allergens, conditions, notes and wellbeing check-ins; the diary stays.
- **Correct** — `/profile`; entries in `/meals`.
- **Object, restrict processing, or complain** — write to {support_contact}. We reply within 30 days.
- You may complain to the Ukrainian Parliament Commissioner for Human Rights; EU users may complain to their national data-protection authority.

## 7. Security

Data is transferred encrypted. Only the bot's server and the administrator can access the database. If a breach affects you, we will tell you in the bot and notify the relevant authority within the time the law requires.

## 8. Age

KusWise is meant for people aged {min_age} and over. If you are 13–17, we strongly recommend getting permission from a parent or guardian first.

## 9. Changes

We will announce material changes in the bot at least 14 days in advance. For any new purpose involving health data we will ask for new consent.
