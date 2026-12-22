# Lipa Pole Pole

Installment payment tracking for Kenyan small businesses with M-Pesa (via FluxPay) integration.

## Live Demo

- **Tracking Page**: [https://lipa-polepole-api.victorlewismurimi.workers.dev/track/ClaWVn4kucE](https://lipa-polepole-api.victorlewismurimi.workers.dev/track/ClaWVn4kucE)

## About

Lipa Pole Pole ("pay slowly" in Swahili) helps small businesses manage installment payments. Vendors create payment plans for customers, who get a shareable tracking link to view their balance, payment history, and pay via M-Pesa STK Push — no login required. The tracking page includes WhatsApp-friendly OG meta tags for rich previews when shared.

## Architecture

```
backend/   — Cloudflare Worker (Python) + D1 (SQLite)
frontend/  — React 19 + Vite
```

### Backend

- Cloudflare Workers Python (`python_workers`) with a small custom router
- D1 (SQLite) for persistence; money stored as integer cents
- FluxPay M-Pesa STK Push integration (server-side secrets only)
- JWT auth (vendor login)
- Public tracking page with OG meta tags (WhatsApp preview)

### Frontend

- React + Vite + Tailwind
- Public customer tracking page + vendor dashboard

## Local Development (recommended: no Docker)

### 1) Backend (Worker + D1)

```bash
cd backend
cp .dev.vars.example .dev.vars
# Fill FLUXPAY_* for this project's own FluxPay business (UI-first setup in FluxPay dashboard)

# Apply D1 migration (required for FluxPay fields)
npx wrangler d1 execute lipa-polepole-db --local --file=src/db/migrations/005_fluxpay_fields.sql

# Run worker locally
npx wrangler dev
```

### 2) Frontend

```bash
cd frontend
npm install
npm run dev
```

## FluxPay (M-Pesa) local test flow

This project must use its **own FluxPay business/merchant credentials** (no shared secrets).

1. **Phase 0 (UI first):** FluxPay dashboard -> sign up dedicated Lipa Pole Pole business -> create API key -> validate key -> save `FLUXPAY_API_KEY/SECRET` in `backend/.dev.vars`.
2. **Apply D1 migration** (local + remote before deploy):
   ```bash
   cd backend
   npx wrangler d1 execute lipa-polepole-db --local --file=src/db/migrations/005_fluxpay_fields.sql
   npx wrangler d1 execute lipa-polepole-db --file=src/db/migrations/005_fluxpay_fields.sql
   ```
3. **Run locally** (`npx wrangler dev`) and expose webhook with ngrok:
   ```bash
   ngrok http 8787
   ```
4. **Register webhook (dashboard UI first):** URL = `https://<ngrok>/api/v1/payments/fluxpay/webhook`, events `payment.success`, `payment.failed`.
   - Automation alternative: `python backend/scripts/register_fluxpay_webhook.py --url https://<ngrok>/api/v1/payments/fluxpay/webhook`
5. Copy webhook secret to `FLUXPAY_WEBHOOK_SECRET` in `.dev.vars`, restart `wrangler dev`, then **send dashboard Test Ping** (expect 2xx). `ping` is acknowledged.
6. **Sandbox STK test:** open a public `/track/{trackingToken}` link and pay with `254708374149`. Verify balance updates, webhook reconciliation, replay/idempotency (no duplicate credit), and poll fallback (`/api/v1/payments/fluxpay/status/{checkoutRequestId}`).
7. **After ngrok restart:** re-register/update webhook URL and send Test Ping before another STK.

Deployed webhook URL: `https://<worker-domain>/api/v1/payments/fluxpay/webhook`

## Public Tracking

Each plan generates a short tracking token. Customers visit:

```
GET /track/{tracking_token}
```

The page shows their balance, payment history, and an M-Pesa payment form — no login required.

## Notes

- Do not commit `.dev.vars` or secrets.
- Legacy Daraja callback remains only as a temporary rollback path; remove/disable after FluxPay is confirmed.

## License

MIT
