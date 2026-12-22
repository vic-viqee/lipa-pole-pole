-- Add FluxPay gateway fields while preserving existing Daraja/manual payment data.
ALTER TABLE mpesa_stk_requests ADD COLUMN provider TEXT NOT NULL DEFAULT 'daraja';
ALTER TABLE mpesa_stk_requests ADD COLUMN reference TEXT;
ALTER TABLE mpesa_stk_requests ADD COLUMN idempotency_key TEXT;
ALTER TABLE mpesa_stk_requests ADD COLUMN failure_reason TEXT;
ALTER TABLE mpesa_stk_requests ADD COLUMN updated_at TEXT;

CREATE INDEX IF NOT EXISTS idx_stk_reference ON mpesa_stk_requests(reference);
CREATE INDEX IF NOT EXISTS idx_stk_provider ON mpesa_stk_requests(provider);

ALTER TABLE payments ADD COLUMN checkout_request_id TEXT;
ALTER TABLE payments ADD COLUMN reference TEXT;
ALTER TABLE payments ADD COLUMN failure_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_payments_checkout_request ON payments(checkout_request_id);
CREATE INDEX IF NOT EXISTS idx_payments_reference ON payments(reference);
