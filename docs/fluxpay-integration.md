# FluxPay integration (Lipa Pole Pole)

Lipa Pole Pole uses **its own FluxPay business/merchant** and its own credentials. Do not reuse credentials from other projects. Direct Daraja STK is replaced by FluxPay; the public `/track/{trackingToken}` UX is unchanged.

## Phase 0 — merchant + API key (UI first)

1. Sign up a dedicated FluxPay business for Lipa Pole Pole in the dashboard.
2. Create an API key named `lpp-sandbox`. Copy key (`fpk_...`) and secret once.
3. Put secrets in the Worker environment (dashboard UI/secrets or local `.dev.vars`):
   - `FLUXPAY_API_KEY=...`
   - `FLUXPAY_API_SECRET=...`
   - `FLUXPAY_BASE_URL=https://fluxpay-backend.onrender.com`
   - `FLUXPAY_WEBHOOK_SECRET=...` (Phase 1)
4. Validate with `GET /api/v1/business` (`X-API-Key`/`X-API-Secret`) before any STK test.

## D1 migration

Apply `backend/src/db/migrations/005_fluxpay_fields.sql` before deploying the new code:

```bash
cd backend
npx wrangler d1 execute lipa-polepole-db --file=src/db/migrations/005_fluxpay_fields.sql
npx wrangler d1 execute lipa-polepole-db --local --file=src/db/migrations/005_fluxpay_fields.sql
```

## Phase 1 — webhook (after receiver exists)

Local: `cd backend && npx wrangler dev` (default `http://localhost:8787`). Receiver path: `POST /api/v1/payments/fluxpay/webhook`.

1. Start ngrok: `ngrok http 8787`.
2. In the FluxPay dashboard **Webhooks**, create/update a webhook named `lipa-pole-pole`:
   - URL: `<ngrok-url>/api/v1/payments/fluxpay/webhook`
   - Events: `payment.success`, `payment.failed`
3. Copy the webhook secret into `FLUXPAY_WEBHOOK_SECRET` and restart the Worker.
4. Send **Test ping** in the dashboard; receiver returns 2xx and ignores `ping` (unknown events are acked).
5. Deployed URL: `https://<worker-domain>/api/v1/payments/fluxpay/webhook`.

**ngrok lifecycle:** tunnel restart changes URL. Update/re-register webhook, then test ping before STK.

## Contract / safety

- Initiate: `POST /api/v1/payments` with `X-API-Key`, `X-API-Secret`, `X-Idempotency-Key`.
- Status polling: `GET /api/v1/payments/{checkoutRequestId}` (consumer gateway endpoint). Frontend calls local `/api/v1/payments/fluxpay/status/{checkoutRequestId}`, which queries FluxPay and reconciles.
- Webhook: HMAC-SHA256 over **raw bytes** (`X-Webhook-Signature`), constant-time compare; missing secret in production returns 503.
- Preserved Daraja-era safety: amount equality, pending-state guard, receipt uniqueness, atomic D1 update, replay no-op, never downgrade success to failed.
- Reference format `LPP-PLAN-*`, idempotency key `<reference>-init`. Store checkout id + reference on `mpesa_stk_requests`/`payments`.
- Reversals out of scope.

## Manual sandbox STK

Open a public track link, pay with `254708374149`; webhook should mark payment completed and update balance. Replay the delivery from the dashboard to confirm no duplicate payment/credit.
