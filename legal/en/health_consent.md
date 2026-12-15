# Health-data consent

> Draft for the owner, not legal advice. `{…}` placeholders: see `legal/README.md`.
> Shown **once**, before the first wellbeing check-in or the first time the health profile (allergens, conditions, notes) is filled in. Without a tap on "I agree" we don't store this data.

## Consent request (key `consent.health.prompt`)

```text
🩺 <b>Health data — separate consent</b>

To link food with how you feel and warn you about allergens, KusWise needs to store:
• how you feel (for example "bloating", "heartburn") and when;
• your allergens, conditions and health notes.

<b>How we use it</b>
• Only for your own tips, warnings and reports.
• We send it to OpenAI for analysis — without your name or @username.
• We never sell or show it to anyone. Other people see it only if you share a report yourself.

<b>Your choice</b>
• It's optional. Without consent the diary, calories and everything else work as usual — just without wellbeing and the health profile.
• You can withdraw consent any time: /privacy → "Withdraw consent". We delete this data straight away.

KusWise is not a doctor and doesn't diagnose.

More — /privacy.
```

Buttons: "✅ I agree" · "Not now".

## After "Not now" (key `consent.health.declined`)

```text
OK, we won't store health data. The diary works as usual. Changed your mind? /privacy → "Health data".
```

## After agreeing (key `consent.health.granted`)

```text
✅ Thanks! You can now log how you feel. Withdraw consent — /privacy.
```

## Withdrawal confirmation (key `consent.health.revoke_confirm`)

```text
Withdraw consent for health data?

We'll permanently delete all wellbeing check-ins, allergens, conditions and notes. Your food diary, weight and profile stay. Deleted data can't be restored.
```

Buttons: "Yes, withdraw and delete" · "No, keep it".

## After withdrawal (key `consent.health.revoked`)

```text
Consent withdrawn and health data deleted. We won't collect it again unless you agree again.
```

## For users whose health profile was filled in before 2.0 (key `consent.health.existing_users`)

```text
🩺 Your profile has allergens or conditions. From now on this kind of data needs separate consent.

Agree to keep getting warnings in meal analysis. If you decline, we'll delete this data and keep everything else.
```

Buttons: "✅ I agree" · "Delete health data".
