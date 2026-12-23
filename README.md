# glia-donations

Recurring (monthly) donations for **glia.org**, built as a Frappe app for
ERPNext v16 + Stripe Billing. Each successful monthly charge becomes a
`Donation` record, so donor reporting keeps working after the move off Shopify.

Built for the Glia Shopify → ERPNext migration; pairs with
[`glia-guest-checkout`](https://github.com/GliaX/erpnext-glia-guest-checkout) (anonymous
one-off shop/donation checkout) but is independent of it.

---

## Why a separate app

Upstream WebShop + ERPNext have no recurring-billing flow: a `Payment Request`
is a single charge, and Stripe subscriptions would need custom code anyway. This
app keeps that code (subscriptions, webhook, donor self-service) out of the shop
apps, versioned and testable on its own.

## How it works

```
donation bar (Monthly) → start_recurring_donation
      │                       creates: Recurring Donation (Pending) + Stripe Price (reused)
      ↓                       returns: hosted Stripe Checkout URL (mode=subscription)
Stripe Checkout  ── donor pays ──►  checkout.session.completed ─► status Active
                                    invoice.paid               ─► Donation record + totals
                                    invoice.payment_failed     ─► status Past Due
                                    customer.subscription.deleted ─► status Cancelled
```

- **`Recurring Donation`** — one doc per donor subscription: amount, currency,
  status (`Pending` → `Active` → `Past Due` → `Cancelled`), Stripe ids, next
  charge, charges count, total collected, and a `cancel_token` for the public
  manage page.
- **`Donation Settings`** (single) — enable switch, min/max monthly amount,
  Stripe product name, price lookup prefix, success/cancel paths, webhook secret,
  optional receipt email.
- **`Donation`** — the Glia CRM doctype (a database-level custom doctype, not an
  app). This app only adds three fields (`stripe_invoice_id`, `stripe_payment_intent`,
  `recurring_donation`), relaxes the Shopify-only requirements and adds the
  `Website` source — never redefines the doctype.
- **Manage page** — `/recurring_donation?token=…`: shows status/totals and lets
  the donor cancel with one click (cancels the Stripe subscription immediately).

Idempotency: every webhook handler checks state first (Stripe retries and can
deliver out of order); `invoice.paid` skips if a `Donation` already exists for
that invoice id.

## Endpoints

| Method | Auth | Purpose |
|---|---|---|
| `glia_donations.api.start_recurring_donation(email, full_name, amount, currency, campaign)` | guest | Create the subscription checkout, return the Stripe URL |
| `glia_donations.api.recurring_donation_status(token)` | guest | Status/totals for the manage page |
| `glia_donations.api.cancel_recurring_donation(token, reason)` | guest | Cancel at Stripe and mark the record |
| `glia_donations.webhooks.stripe_webhook` | guest (signed) | Stripe webhook receiver |

## Install

```sh
bench get-app https://github.com/GliaX/erpnext-glia-donations --branch v0.1.0
bench --site <site> install-app glia_donations
bench --site <site> migrate  # applies the Donation custom fields
```

Then, in the desk:

1. **Stripe Settings** — make sure the secret key is set (the same key the
   ERPNext Stripe gateway uses).
2. **Donation Settings** — set the webhook signing secret, review min/max and
   the receipt switch.
3. **Stripe → Developers → Webhooks** — add
   `https://<site>/api/method/glia_donations.webhooks.stripe_webhook` with the
   events `checkout.session.completed`, `invoice.paid`,
   `invoice.payment_failed`, `customer.subscription.deleted`, and paste its
   `whsec_…` into Donation Settings.

## Donation bar wiring

The sitewide bar (in `Website Settings.banner_html` for this site) posts the
monthly choice to `start_recurring_donation` and redirects to the returned URL;
the one-time choice keeps going to the donated product page. See
`~/workspace/glia-server/glia-theme/donation-bar.html`.

## Verifying without charging a card

```sh
# create a checkout session and expire it right away (no charge)
bench --site <site> execute glia_donations.api.start_recurring_donation \
  --kwargs '{"email":"test@example.com","full_name":"Test","amount":10}'
# then: stripe.checkout.Session.expire(<session id>)
```

Webhook handling can be exercised with synthetic events signed with the same
secret (`t=<ts>`, `v1=HMAC_SHA256(secret, "<ts>.<payload>")`).

## Donor thank-you automation (v0.4.0)

`glia_donations.thank_you` sends the branded Email Builder templates from
ERPNext for every new `Donation` (Shopify, Patreon, LaunchGood, Website once
enabled in Donation Settings):

- **One-time** → `Thank you - one time donation auto-reply`
- **Recurring** → `Recurring Giving - Monthly Donor`, first charge/subscription
  start only (not later monthly charges)
- **One thank-you per Contact**; skipped if suppressed (`Contact.unsubscribed`,
  `Do Not Contact`, global/Contact-scoped `Email Unsubscribe`, bounces), no
  email, or synthetic `Donation Boost`. Campaign-level unsubscribes are ignored
  and never modified.
- **Receipts are separate**: only Donation sources listed in the
  `thank_you_receipt_sources` setting (default `Website`, our own platform) get
  the existing Glia receipt. Shopify/Patreon/LaunchGood issue their own.
- The worker (`process_donation`) is enqueued by the `Donation.after_insert`
  hook only after `thank_you_enabled` is on and the `thank_you_activation`
  timestamp has passed; a 15-minute scheduled sweep retries missed/failed rows.

**HVD follow-up:** gifts ≥ 1,000 CAD (or a major-donor contact) are marked and
a `Task Thank You: ` work package is created in OpenProject (default project
84 / type 13) through the token in Donation Settings. One task per donor per
30-day window; failures are retried by the sweep and never block the email.

**Commands (no sends unless explicitly requested):**

```sh
# send both template previews to one address (no Donation flags, no OP tasks)
bench --site asset.glia.org execute glia_donations.thank_you.send_previews \
  --kwargs '{"recipient":"tarek@tarek.org"}'

# backfill: dry run by default (gift-date cutoff 2026-11-01, one per Contact)
bench --site asset.glia.org execute glia_donations.thank_you.backfill
# actual run (creates HVD tasks for gifts after the cutoff too)
bench --site asset.glia.org execute glia_donations.thank_you.backfill \
  --kwargs '{"dry_run":0}'

# read-only OpenProject token check
bench --site asset.glia.org execute glia_donations.thank_you.check_openproject
```

## Limits / next steps

- Monthly only (the code has quarter/year interval support in the model but the
  bar exposes monthly).
- No donor portal beyond cancel: changing amount/card happens through Stripe's
  receipt/billing links.
- Accounting: charges create `Donation` records, not Payment Entries; booking
  to the ledger is still a separate task (Stripe fees, party accounts).
- Receipts: simple inline receipt for our-platform gifts; third-party platforms
  issue their own receipts. The branded thank-you templates are separate.

## Licence

MIT — see `license.txt`.
