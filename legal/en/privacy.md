# Privacy — short chat version (`/privacy`)

> Draft for the owner, not legal advice. `{…}` placeholders: see `legal/README.md`.
> Full version: [`privacy_full.md`](privacy_full.md). Markup: Telegram HTML (`<b>`).

```text
🔒 <b>Privacy at KusWise</b>

<b>What we store</b>
• Food entries: description, ingredients, calories and macros, time.
• Photos: only Telegram's reference to the file. We don't copy the photos themselves.
• Voice notes: not stored. We turn them into text, and only the text of the entry is kept.
• Profile: age, sex, height, weight, goal, calorie target, time zone, language.
• Weight and water by day.
• Health data (only with your consent): allergens, conditions, notes, how-you-feel check-ins.
• Payments: date, amount in Stars, plan and Telegram payment ID. We never see your card.
• Your Telegram ID, name and @username.

<b>Why</b>
To keep your diary, count calories, answer questions about your history, warn you about allergens and unlock Premium after payment.

<b>Who we share it with</b>
• OpenAI — to read photos, voice and text and prepare replies. We don't send your name or @username. Under OpenAI's API terms this data is not used to train models.
• Telegram — the bot and payments run through it.
• Vercel (servers) and Neon (database) — where the bot runs and data is stored.
• Sentry — error reports, without your name or contacts.
We don't sell data or show ads.

<b>How long we keep it</b>
• After {inactive_months} months of inactivity we send a warning. If you stay inactive for {inactive_grace_days} more days after delivery, we delete your diary, profile and health data. We keep them while Premium is active.
• /ask conversation — 1 hour.
• Manually saved conversations — until deleted.
• Current in-app meal plan — until replaced or account deletion.
• Full AI response for each meal — {ai_raw_days} days.
• We keep payment records separately for refunds, disputes and accounting. Some records, including trial history, can remain after account deletion.

<b>Your rights</b>
/export — get all your data as a file.
/delete — delete your account and diary.
/privacy → "Withdraw consent" — delete health data, keep the diary.
Fix your profile — /profile.

<b>Contact</b>
{operator_name}, {support_contact}

Full policy: {privacy_full_url}
```
