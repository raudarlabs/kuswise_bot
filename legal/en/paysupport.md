# Payment support (`/paysupport`)

> Draft for the owner, not legal advice. `{…}` placeholders: see `legal/README.md`.

## Reply to `/paysupport` (key `paysupport.intro`)

```text
💳 <b>Payment support</b>

We handle payments and refunds ourselves. Telegram support and @BotSupport cannot help with purchases made in this bot.

<b>What we can help with</b>
• Refund of your first Premium payment — within 7 days of paying, no questions asked.
• Stars were charged but Premium didn't appear.
• Cancel auto-renewal — /premium → "Cancel auto-renewal".
• Anything else: double charge, wrong plan, a question about a receipt.

<b>How to reach us</b>
Describe what happened in your next message. Please include:
• the payment date;
• what you bought (month, year, streak restore);
• the payment ID — it's in the bot's receipt or in Telegram: Settings → My Stars → the transaction.

We reply within {support_response_days} business days. Refunded Stars go back to your Telegram balance.

Can't write here? {support_contact}
Payment and refund terms — /terms.
```

Buttons: "↩️ Refund first payment" · "✍️ Write to support" · "Cancel".

## After the user sends a description (key `paysupport.received`)

```text
✅ Got it. We'll reply here in the chat within {support_response_days} business days.
```

## Refund done (key `paysupport.refunded`)

```text
↩️ We've returned {stars} ⭐ to your Telegram balance. Premium is off; all your entries are still here.
```

## Refund outside the 7-day rule (key `paysupport.refund_review`)

```text
This payment is more than 7 days after your first payment, so we'll review the request individually. We'll reply within {support_response_days} business days.
```

## Telegram-support notice (key `paysupport.telegram_cant_help`)

A short line for the post-payment receipt, as Telegram requires:

```text
Questions about this payment — /paysupport. Telegram support can't help with purchases in bots.
```
