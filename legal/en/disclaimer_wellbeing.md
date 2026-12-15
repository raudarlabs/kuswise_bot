# Disclaimer for the "Find out what doesn't agree with me" goal

> Draft for the owner, not legal advice. Section 7 of `RELEASE_2_0_PLAN.md`.

## First message after choosing the goal (key `wellbeing.disclaimer`)

Shown once, when the user picks the wellbeing goal, before the consent request (`health_consent.md`).

```text
🔎 <b>How it works</b>

You log food and how you feel afterwards. Over time KusWise points out what tends to come before you feel worse.

Important:
• These are observations from your entries, not a diagnosis. A suspect food is a reason to talk to a doctor, not to cut it out on your own.
• KusWise doesn't replace a doctor or tests.
• The bot doesn't watch for danger by itself. If you suddenly feel much worse, call emergency services.

🚨 <b>See a doctor or call 103 (Ukraine) / 112 (EU) right away</b> if you have:
• blood in stool or vomit, or black stool;
• severe or lasting stomach pain;
• vomiting that doesn't stop;
• fainting or severe weakness;
• difficulty breathing, swelling of lips, tongue or throat, or a rash all over after eating.
```

## Reply to an alarming symptom in a wellbeing note (key `wellbeing.red_flag`)

Sent instead of any food advice when the wellbeing text mentions blood, severe or lasting pain, vomiting, fainting, difficulty breathing or swelling.

```text
🚨 What you described may be serious. Please see a doctor, and if it's severe or getting worse quickly, call emergency services — 103 or 112 in Ukraine, 112 in the EU.

We've saved your check-in. We won't give food tips right now — the first thing is for a doctor to see you.
```

## Footer under patterns (key `wellbeing.pattern_footer`)

```text
This is an observation, not a conclusion. Talk it over with your doctor.
```
