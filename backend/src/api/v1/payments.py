import json
from datetime import datetime, timezone
from typing import Any

from core.config import get_settings
from core.deps import extract_token, get_current_vendor, get_d1
from core.money import to_cents, to_ksh
from core.router import (
    HTTPException,
    Router,
    json_response,
    parse_json_body,
    parse_raw_body,
)
from core.validate import validate_kenyan_phone, validate_positive_float, validate_positive_int
from db.d1 import D1
from services.fluxpay import get_payment_status, initiate_stk_push, normalize_phone, verify_signature
from services.mpesa import MpesaError, MpesaTimeoutError, parse_callback

router = Router(prefix="/api/v1/payments")


def _mask_id(value: str | None) -> str:
    if not value:
        return "-"
    text = str(value)
    if len(text) <= 8:
        return "***"
    return f"{text[:4]}...{text[-4:]}"


def _log_mpesa_callback(event: str, **fields) -> None:
    # Redacted: never log full callback bodies, phone numbers, tokens, keys, or secrets.
    safe = {k: v for k, v in fields.items() if v is not None}
    parts = " ".join(f"{k}={v}" for k, v in safe.items())
    print(f"[mpesa_callback] event={event} {parts}".rstrip())


def _callback_ack() -> dict:
    return {"ResultCode": 0, "ResultDesc": "Accepted"}


@router.post("")
async def init_payment(request, env, params):
    data = await parse_json_body(request)
    amount = validate_positive_float(data, "amount")
    plan_id = validate_positive_int(data, "plan_id")

    token = extract_token(request)
    vendor = await get_current_vendor(env, token)
    d1: D1 = get_d1(env)

    plan = await d1.query_one(
        "SELECT id, total_price, deposit_paid, amount_paid, status, vendor_id "
        "FROM installment_plans WHERE id = ? AND vendor_id = ?",
        plan_id, vendor["id"],
    )
    if not plan:
        raise HTTPException(404, "Plan not found")
    if plan["status"] != "active":
        raise HTTPException(400, "Plan is not active")

    amount_cents = to_cents(amount)
    remaining = plan["total_price"] - plan["deposit_paid"] - plan["amount_paid"]
    if amount_cents > remaining:
        raise HTTPException(
            400,
            f"Amount exceeds remaining balance of {to_ksh(remaining)}",
        )

    recorded_at = datetime.now(timezone.utc).isoformat()

    # Manual/vendor-recorded payments are saved as 'confirmed' and credited immediately.
    # This matches the current frontend flow (vendor records a cash/offline receipt and the
    # UI refreshes plan balance/history). Guarded batch ensures payment insert + balance
    # update + completion succeed or fail together, and prevents over-credit at commit time.
    batch_results = await d1.batch([
        (
            "INSERT INTO payments (amount, plan_id, status, recorded_by_vendor_id, created_at) "
            "SELECT ?, ?, 'confirmed', ?, ? "
            "WHERE EXISTS ("
            "  SELECT 1 FROM installment_plans p "
            "  WHERE p.id = ? AND p.vendor_id = ? AND p.status = 'active' "
            "    AND (p.total_price - p.deposit_paid - p.amount_paid) >= ?"
            ")",
            [
                amount_cents, plan_id, vendor["id"], recorded_at,
                plan_id, vendor["id"], amount_cents,
            ],
        ),
        (
            "UPDATE installment_plans SET amount_paid = amount_paid + ? "
            "WHERE id = ? AND vendor_id = ? AND status = 'active' "
            "AND (total_price - deposit_paid - amount_paid) >= ? "
            "AND EXISTS ("
            "  SELECT 1 FROM payments "
            "  WHERE plan_id = ? AND recorded_by_vendor_id = ? AND created_at = ? "
            "    AND amount = ? AND status = 'confirmed'"
            ")",
            [
                amount_cents, plan_id, vendor["id"], amount_cents,
                plan_id, vendor["id"], recorded_at, amount_cents,
            ],
        ),
        (
            "UPDATE installment_plans SET status = 'completed' "
            "WHERE id = ? AND vendor_id = ? AND status = 'active' "
            "AND (total_price - deposit_paid - amount_paid) <= 0 "
            "AND EXISTS ("
            "  SELECT 1 FROM payments "
            "  WHERE plan_id = ? AND recorded_by_vendor_id = ? AND created_at = ? "
            "    AND amount = ? AND status = 'confirmed'"
            ")",
            [plan_id, vendor["id"], plan_id, vendor["id"], recorded_at, amount_cents],
        ),
    ])

    def _changes(res):
        if not isinstance(res, dict):
            return None
        meta = res.get("meta") or {}
        if isinstance(meta, dict):
            for key in ("changes", "rows_written", "changed_db_rows"):
                if key in meta and meta[key] is not None:
                    try:
                        return int(meta[key])
                    except (TypeError, ValueError):
                        return None
        return None

    insert_changes = _changes(batch_results[0]) if isinstance(batch_results, list) and batch_results else None
    if insert_changes == 0:
        raise HTTPException(409, "Payment could not be recorded; plan may have changed")

    updated_plan = await d1.query_one(
        "SELECT total_price, deposit_paid, amount_paid FROM installment_plans WHERE id = ?",
        plan_id,
    )
    if not updated_plan:
        raise HTTPException(500, "Failed to load updated plan")

    remaining = updated_plan["total_price"] - updated_plan["deposit_paid"] - updated_plan["amount_paid"]
    payment = await d1.query_one(
        "SELECT id, amount, mpesa_transaction_id, plan_id, created_at "
        "FROM payments "
        "WHERE plan_id = ? AND recorded_by_vendor_id = ? AND created_at = ? AND amount = ? "
        "  AND status = 'confirmed' "
        "ORDER BY id DESC LIMIT 1",
        plan_id, vendor["id"], recorded_at, amount_cents,
    )
    if not payment:
        raise HTTPException(500, "Failed to create payment")

    return json_response({
        "id": payment["id"],
        "amount": to_ksh(payment["amount"]),
        "mpesa_transaction_id": payment["mpesa_transaction_id"],
        "plan_id": payment["plan_id"],
        "created_at": payment["created_at"],
        "remaining_balance": to_ksh(max(remaining, 0)),
    }, status=201)


@router.get("")
async def list_payments(request, env, params):
    token = extract_token(request)
    vendor = await get_current_vendor(env, token)
    d1: D1 = get_d1(env)

    rows = await d1.query(
        "SELECT p.id, p.amount, p.mpesa_transaction_id, p.plan_id, p.created_at "
        "FROM payments p "
        "JOIN installment_plans ip ON ip.id = p.plan_id "
        "WHERE ip.vendor_id = ? "
        "ORDER BY p.created_at DESC",
        vendor["id"],
    )
    return json_response([
        {
            "id": r["id"],
            "amount": to_ksh(r["amount"]),
            "mpesa_transaction_id": r["mpesa_transaction_id"],
            "plan_id": r["plan_id"],
            "created_at": r["created_at"],
        }
        for r in rows
    ])


@router.get("/public/{tracking_token}")
async def list_payments_public(request, env, params):
    tracking_token = params["tracking_token"]
    d1: D1 = get_d1(env)

    plan = await d1.query_one(
        "SELECT id FROM installment_plans WHERE tracking_token = ?",
        tracking_token,
    )
    if not plan:
        raise HTTPException(404, "Plan not found")

    rows = await d1.query(
        "SELECT id, amount, mpesa_transaction_id, plan_id, created_at "
        "FROM payments WHERE plan_id = ? ORDER BY created_at DESC",
        plan["id"],
    )
    return json_response([
        {
            "id": r["id"],
            "amount": to_ksh(r["amount"]),
            "mpesa_transaction_id": r["mpesa_transaction_id"],
            "plan_id": r["plan_id"],
            "created_at": r["created_at"],
        }
        for r in rows
    ])


@router.get("/plan/{plan_id}")
async def list_payments_for_plan(request, env, params):
    plan_id = int(params["plan_id"])
    token = extract_token(request)
    vendor = await get_current_vendor(env, token)
    d1: D1 = get_d1(env)

    plan = await d1.query_one(
        "SELECT id FROM installment_plans WHERE id = ? AND vendor_id = ?",
        plan_id, vendor["id"],
    )
    if not plan:
        raise HTTPException(404, "Plan not found")

    rows = await d1.query(
        "SELECT id, amount, mpesa_transaction_id, plan_id, created_at "
        "FROM payments WHERE plan_id = ? ORDER BY created_at DESC",
        plan_id,
    )
    return json_response([
        {
            "id": r["id"],
            "amount": to_ksh(r["amount"]),
            "mpesa_transaction_id": r["mpesa_transaction_id"],
            "plan_id": r["plan_id"],
            "created_at": r["created_at"],
        }
        for r in rows
    ])


@router.get("/{payment_id}")
async def get_payment(request, env, params):
    payment_id = int(params["payment_id"])
    token = extract_token(request)
    vendor = await get_current_vendor(env, token)
    d1: D1 = get_d1(env)

    payment = await d1.query_one(
        "SELECT p.id, p.amount, p.mpesa_transaction_id, p.plan_id, p.created_at "
        "FROM payments p "
        "JOIN installment_plans ip ON ip.id = p.plan_id "
        "WHERE p.id = ? AND ip.vendor_id = ?",
        payment_id, vendor["id"],
    )
    if not payment:
        raise HTTPException(404, "Payment not found")
    return json_response({
        "id": payment["id"],
        "amount": to_ksh(payment["amount"]),
        "mpesa_transaction_id": payment["mpesa_transaction_id"],
        "plan_id": payment["plan_id"],
        "created_at": payment["created_at"],
    })



def _coerce_amount_cents(value: Any) -> int | None:
    if value is None:
        return None
    try:
        # FluxPay may return KES as number; M-Pesa callback may be KES. Treat ints/floats as KES.
        return to_cents(float(value))
    except (TypeError, ValueError):
        return None


async def _reconcile_fluxpay_status(
    *,
    d1: D1,
    checkout_request_id: str,
    status: str,
    receipt: str | None,
    amount_kes: Any,
    failure_reason: str | None,
    reference: str | None,
) -> dict[str, Any]:
    """Idempotent reconcile for a FluxPay checkout. Preserves Daraja-era safety guards."""
    stk = await d1.query_one(
        "SELECT id, plan_id, status, requested_amount, checkout_request_id, reference "
        "FROM mpesa_stk_requests WHERE checkout_request_id = ?",
        checkout_request_id,
    )
    if not stk:
        return {"ok": True, "ignored": True, "reason": "unknown_checkout"}

    now = datetime.now(timezone.utc).isoformat()
    checkout_masked = _mask_id(checkout_request_id)
    normalized = (status or "").upper()

    # Never downgrade a recorded success.
    if stk["status"] == "completed":
        return {"ok": True, "ignored": True, "reason": "already_completed"}

    if normalized in {"FAILED", "CANCELLED", "CANCELED"}:
        if stk["status"] == "pending":
            await d1.batch([
                (
                    "UPDATE mpesa_stk_requests SET status = 'failed', processed_at = ?, "
                    "failure_reason = ?, updated_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    [now, (failure_reason or "Payment failed")[:255], now, stk["id"]],
                ),
                (
                    "UPDATE payments SET status = 'failed', failure_reason = ?, "
                    "checkout_request_id = COALESCE(checkout_request_id, ?), "
                    "reference = COALESCE(reference, ?) "
                    "WHERE mpesa_transaction_id = ? AND status = 'pending'",
                    [
                        (failure_reason or "Payment failed")[:255],
                        checkout_request_id,
                        reference or stk.get("reference"),
                        checkout_request_id,
                    ],
                ),
            ])
            _log_mpesa_callback("failed", checkout=checkout_masked, result=normalized)
        return {"ok": True, "status": "failed"}

    if normalized not in {"SUCCESS", "COMPLETED", "PAID"}:
        return {"ok": True, "status": "pending"}

    if not receipt:
        _log_mpesa_callback("reject", reason="missing_receipt", checkout=checkout_masked)
        return {"ok": False, "reason": "missing_receipt"}

    existing_receipt = await d1.query_one(
        "SELECT id FROM payments WHERE mpesa_receipt_number = ?",
        str(receipt),
    )
    if existing_receipt:
        # Replay/no-op: mark STK completed if still pending.
        await d1.batch([
            (
                "UPDATE mpesa_stk_requests SET status = 'completed', processed_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                [now, now, stk["id"]],
            )
        ])
        _log_mpesa_callback("noop", reason="duplicate_receipt", checkout=checkout_masked)
        return {"ok": True, "ignored": True, "reason": "duplicate_receipt"}

    amount_cents = _coerce_amount_cents(amount_kes)
    if amount_cents is None or amount_cents <= 0:
        _log_mpesa_callback("reject", reason="invalid_amount", checkout=checkout_masked)
        return {"ok": False, "reason": "invalid_amount"}

    if int(amount_cents) != int(stk["requested_amount"]):
        _log_mpesa_callback(
            "reject",
            reason="amount_mismatch",
            checkout=checkout_masked,
            expected_cents=str(stk["requested_amount"]),
            got_cents=str(amount_cents),
        )
        return {"ok": False, "reason": "amount_mismatch"}

    plan = await d1.query_one(
        "SELECT id, total_price, deposit_paid, amount_paid, status "
        "FROM installment_plans WHERE id = ?",
        stk["plan_id"],
    )
    if not plan:
        _log_mpesa_callback("reject", reason="plan_not_found", checkout=checkout_masked)
        return {"ok": False, "reason": "plan_not_found"}

    remaining = int(plan["total_price"]) - int(plan["deposit_paid"]) - int(plan["amount_paid"])
    if amount_cents > remaining or plan["status"] != "active":
        _log_mpesa_callback(
            "reject",
            reason="exceeds_remaining_or_inactive",
            checkout=checkout_masked,
            remaining_cents=str(max(remaining, 0)),
            plan_status=str(plan["status"]),
        )
        return {"ok": False, "reason": "exceeds_remaining_or_inactive"}

    receipt_str = str(receipt)
    ref = reference or stk.get("reference")
    await d1.batch([
        (
            "INSERT INTO payments "
            "(amount, mpesa_transaction_id, plan_id, status, phone, mpesa_receipt_number, checkout_request_id, reference) "
            "SELECT ?, ?, ?, 'completed', phone, ?, ?, ? "
            "FROM mpesa_stk_requests WHERE id = ? AND status = 'pending'",
            [amount_cents, checkout_request_id, stk["plan_id"], receipt_str, checkout_request_id, ref, stk["id"]],
        ),
        (
            "UPDATE installment_plans SET amount_paid = amount_paid + ? "
            "WHERE id = ? AND status = 'active' "
            "AND (total_price - deposit_paid - amount_paid) >= ? "
            "AND EXISTS (SELECT 1 FROM mpesa_stk_requests WHERE id = ? AND status = 'pending') "
            "AND EXISTS (SELECT 1 FROM payments WHERE mpesa_receipt_number = ? AND plan_id = ?)",
            [amount_cents, stk["plan_id"], amount_cents, stk["id"], receipt_str, stk["plan_id"]],
        ),
        (
            "UPDATE installment_plans SET status = 'completed' "
            "WHERE id = ? AND status = 'active' "
            "AND (total_price - deposit_paid - amount_paid) <= 0 "
            "AND EXISTS (SELECT 1 FROM payments WHERE mpesa_receipt_number = ? AND plan_id = ?)",
            [stk["plan_id"], receipt_str, stk["plan_id"]],
        ),
        (
            "UPDATE mpesa_stk_requests SET status = 'completed', processed_at = ?, updated_at = ?, reference = COALESCE(?, reference) "
            "WHERE id = ? AND status = 'pending' "
            "AND EXISTS (SELECT 1 FROM payments WHERE mpesa_receipt_number = ? AND plan_id = ?)",
            [now, now, ref, stk["id"], receipt_str, stk["plan_id"]],
        ),
    ])
    _log_mpesa_callback("completed", checkout=checkout_masked)
    return {"ok": True, "status": "completed"}


@router.post("/mpesa/stk/{tracking_token}")
async def stk_push(request, env, params):
    tracking_token = params["tracking_token"]
    data = await parse_json_body(request)
    try:
        phone = validate_kenyan_phone(data.get("phone", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    amount_ksh = data.get("amount")

    if not isinstance(amount_ksh, (int, float)) or amount_ksh <= 0:
        raise HTTPException(400, "Positive amount required")

    d1 = get_d1(env)
    plan = await d1.query_one(
        "SELECT id, total_price, deposit_paid, amount_paid, status "
        "FROM installment_plans WHERE tracking_token = ?",
        tracking_token,
    )
    if not plan:
        raise HTTPException(404, "Plan not found")
    if plan["status"] != "active":
        raise HTTPException(400, "Plan is not active")

    amount_cents = to_cents(amount_ksh)
    remaining = plan["total_price"] - plan["deposit_paid"] - plan["amount_paid"]
    if amount_cents > remaining:
        raise HTTPException(
            400,
            f"Amount exceeds remaining balance of {to_ksh(remaining)}",
        )

    settings = get_settings()
    api_key = settings.get("FLUXPAY_API_KEY", "")
    api_secret = settings.get("FLUXPAY_API_SECRET", "")
    base_url = settings.get("FLUXPAY_BASE_URL", "https://fluxpay-backend.onrender.com")
    timeout_seconds = int(settings.get("FLUXPAY_TIMEOUT_SECONDS", 20))

    if not api_key or not api_secret:
        raise HTTPException(500, "FluxPay not configured")

    # Stable reference/idempotency: create a pending row first to avoid COUNT() races.
    import uuid as _uuid

    attempt_id = _uuid.uuid4().hex[:12]
    reference = f"LPP-PLAN-{plan['id']}-{attempt_id}"
    idempotency_key = f"{reference}-init"
    now = datetime.now(timezone.utc).isoformat()
    placeholder_checkout = f"pending:{attempt_id}"

    await d1.execute(
        "INSERT INTO mpesa_stk_requests "
        "(checkout_request_id, merchant_request_id, plan_id, phone, requested_amount, status, provider, reference, idempotency_key, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'initiating', 'fluxpay', ?, ?, ?, ?)",
        placeholder_checkout, "", plan["id"], phone.strip(), amount_cents, reference, idempotency_key, now, now,
    )

    try:
        result = await initiate_stk_push(
            api_key=api_key,
            api_secret=api_secret,
            base_url=base_url,
            amount_ksh=int(amount_ksh),
            phone=phone,
            reference=reference,
            description=f"Lipa Pole Pole plan {plan['id']}",
            idempotency_key=idempotency_key,
            timeout_seconds=timeout_seconds,
        )
    except (MpesaTimeoutError, MpesaError):
        await d1.execute(
            "UPDATE mpesa_stk_requests SET status = 'failed', failure_reason = ?, updated_at = ? "
            "WHERE checkout_request_id = ? AND status = 'initiating'",
            "Payment initiation failed", datetime.now(timezone.utc).isoformat(), placeholder_checkout,
        )
        raise HTTPException(502, "Payment request failed. Please try again.")

    checkout_request_id = result["checkout_request_id"]
    now = datetime.now(timezone.utc).isoformat()
    await d1.execute(
        "UPDATE mpesa_stk_requests SET checkout_request_id = ?, status = 'pending', updated_at = ? "
        "WHERE checkout_request_id = ? AND status = 'initiating'",
        checkout_request_id, now, placeholder_checkout,
    )

    return json_response({
        "checkout_request_id": checkout_request_id,
        "merchant_request_id": None,
        "response_description": "STK push initiated",
        "amount_ksh": int(amount_ksh),
        "reference": reference,
        "status": "PENDING",
    })


@router.post("/fluxpay/webhook")
async def fluxpay_webhook(request, env, params):
    settings = get_settings()
    secret = (settings.get("FLUXPAY_WEBHOOK_SECRET") or "").strip()
    raw_body = await parse_raw_body(request)
    signature = None
    if hasattr(request, "headers"):
        signature = request.headers.get("X-Webhook-Signature") or request.headers.get("x-webhook-signature")

    if not secret:
        # Fail closed in production; misconfiguration should be visible.
        if (settings.get("ENVIRONMENT") or "").lower() == "production":
            _log_mpesa_callback("reject", reason="missing_webhook_secret")
            return json_response({"detail": "Webhook secret not configured"}, status=503)
        _log_mpesa_callback("reject", reason="missing_webhook_secret_dev")
        return json_response({"detail": "Webhook secret not configured"}, status=401)

    if not verify_signature(raw_body, signature, secret):
        _log_mpesa_callback("reject", reason="invalid_signature")
        return json_response({"detail": "Invalid signature"}, status=401)

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return json_response({"detail": "Invalid JSON"}, status=400)

    event = str(body.get("event") or "")
    payload = body.get("data") if isinstance(body.get("data"), dict) else {}

    # Ack test/unknown events with 2xx (FluxPay sends "ping" on test).
    if event not in {"payment.success", "payment.failed"}:
        return json_response({"received": True, "ignored": True, "event": event})

    checkout_request_id = (
        payload.get("checkoutRequestId")
        or payload.get("checkout_request_id")
        or payload.get("CheckoutRequestID")
    )
    if not checkout_request_id:
        _log_mpesa_callback("reject", reason="missing_checkout_request_id")
        return json_response({"received": True, "ignored": True, "reason": "missing_checkout_request_id"})

    reference = payload.get("reference") or payload.get("accountReference") or payload.get("account_reference")
    receipt = payload.get("mpesaReceiptNo") or payload.get("mpesa_receipt_no") or payload.get("receipt_number")
    amount = payload.get("amount") if payload.get("amount") is not None else payload.get("amountKes")
    failure_reason = payload.get("failureReason") or payload.get("resultDesc") or payload.get("result_desc")

    status = "SUCCESS" if event == "payment.success" else "FAILED"
    d1 = get_d1(env)
    try:
        result = await _reconcile_fluxpay_status(
            d1=d1,
            checkout_request_id=str(checkout_request_id),
            status=status,
            receipt=str(receipt) if receipt else None,
            amount_kes=amount,
            failure_reason=str(failure_reason) if failure_reason else None,
            reference=str(reference) if reference else None,
        )
    except Exception as e:
        # Never leak internals; log type only.
        _log_mpesa_callback("error", reason=type(e).__name__, checkout=_mask_id(str(checkout_request_id)))
        # Return 200 to avoid noisy retries for logic errors; reconciliation is idempotent and can be replayed.
        return json_response({"received": True, "error": "processing_error"})

    return json_response({"received": True, "event": event, "result": result})


@router.get("/fluxpay/status/{checkout_request_id}")
async def fluxpay_status(request, env, params):
    """Polling fallback: query FluxPay status and reconcile (idempotent)."""
    checkout_request_id = params["checkout_request_id"]
    settings = get_settings()
    api_key = settings.get("FLUXPAY_API_KEY", "")
    api_secret = settings.get("FLUXPAY_API_SECRET", "")
    base_url = settings.get("FLUXPAY_BASE_URL", "https://fluxpay-backend.onrender.com")
    timeout_seconds = int(settings.get("FLUXPAY_TIMEOUT_SECONDS", 20))
    if not api_key or not api_secret:
        raise HTTPException(500, "FluxPay not configured")

    d1 = get_d1(env)
    stk = await d1.query_one(
        "SELECT checkout_request_id, status, reference, plan_id FROM mpesa_stk_requests WHERE checkout_request_id = ?",
        checkout_request_id,
    )
    if not stk:
        raise HTTPException(404, "Payment request not found")

    try:
        remote = await get_payment_status(
            api_key=api_key,
            api_secret=api_secret,
            base_url=base_url,
            checkout_request_id=checkout_request_id,
            timeout_seconds=timeout_seconds,
        )
    except MpesaTimeoutError:
        raise HTTPException(502, "Payment status request timed out. Please try again.")
    except MpesaError:
        raise HTTPException(502, "Payment status request failed. Please try again.")

    reconcile = await _reconcile_fluxpay_status(
        d1=d1,
        checkout_request_id=checkout_request_id,
        status=str(remote.get("status") or ""),
        receipt=remote.get("mpesa_receipt_number"),
        amount_kes=remote.get("amount"),
        failure_reason=remote.get("failure_reason"),
        reference=remote.get("reference") or stk.get("reference"),
    )

    latest = await d1.query_one(
        "SELECT status, reference, failure_reason FROM mpesa_stk_requests WHERE checkout_request_id = ?",
        checkout_request_id,
    )
    return json_response({
        "checkoutRequestId": checkout_request_id,
        "status": (latest or {}).get("status", stk.get("status")),
        "reference": (latest or {}).get("reference") or stk.get("reference"),
        "failureReason": (latest or {}).get("failure_reason"),
        "reconcile": reconcile,
    })


# Legacy Daraja callback kept for rollback safety; FluxPay webhook is the canonical path.
@router.post("/mpesa/callback")
async def mpesa_callback(request, env, params):
    try:
        body = await parse_json_body(request)
        cb = parse_callback(body)

        checkout_request_id = cb.get("checkout_request_id")
        if not checkout_request_id:
            _log_mpesa_callback("reject", reason="missing_checkout_request_id")
            return json_response(_callback_ack())

        d1 = get_d1(env)
        stk = await d1.query_one(
            "SELECT id, plan_id, status, requested_amount "
            "FROM mpesa_stk_requests WHERE checkout_request_id = ?",
            checkout_request_id,
        )
        if not stk:
            _log_mpesa_callback(
                "reject", reason="unknown_checkout_request_id", checkout=_mask_id(checkout_request_id)
            )
            return json_response(_callback_ack())

        now = datetime.now(timezone.utc).isoformat()
        checkout_masked = _mask_id(checkout_request_id)

        if stk["status"] != "pending":
            _log_mpesa_callback(
                "noop", reason="stk_not_pending", checkout=checkout_masked, status=stk["status"]
            )
            return json_response(_callback_ack())

        result_code = cb.get("result_code")
        if result_code != 0:
            await d1.batch([
                (
                    "UPDATE mpesa_stk_requests SET status = 'failed', processed_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    [now, stk["id"]],
                )
            ])
            _log_mpesa_callback(
                "failed", checkout=checkout_masked, result_code=str(result_code)
            )
            return json_response(_callback_ack())

        receipt = cb.get("receipt_number")
        if not receipt:
            _log_mpesa_callback("reject", reason="missing_receipt", checkout=checkout_masked)
            return json_response(_callback_ack())

        existing_receipt = await d1.query_one(
            "SELECT id FROM payments WHERE mpesa_receipt_number = ?",
            str(receipt),
        )
        if existing_receipt:
            await d1.batch([
                (
                    "UPDATE mpesa_stk_requests SET status = 'completed', processed_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    [now, stk["id"]],
                )
            ])
            _log_mpesa_callback("noop", reason="duplicate_receipt", checkout=checkout_masked)
            return json_response(_callback_ack())

        amount_raw = cb.get("amount")
        if amount_raw is None:
            _log_mpesa_callback("reject", reason="missing_amount", checkout=checkout_masked)
            return json_response(_callback_ack())

        try:
            amount_cents = to_cents(float(amount_raw))
        except (TypeError, ValueError):
            _log_mpesa_callback("reject", reason="invalid_amount", checkout=checkout_masked)
            return json_response(_callback_ack())

        if amount_cents <= 0:
            _log_mpesa_callback("reject", reason="non_positive_amount", checkout=checkout_masked)
            return json_response(_callback_ack())

        if int(amount_cents) != int(stk["requested_amount"]):
            _log_mpesa_callback(
                "reject",
                reason="amount_mismatch",
                checkout=checkout_masked,
                expected_cents=str(stk["requested_amount"]),
                got_cents=str(amount_cents),
            )
            return json_response(_callback_ack())

        plan = await d1.query_one(
            "SELECT id, total_price, deposit_paid, amount_paid, status "
            "FROM installment_plans WHERE id = ?",
            stk["plan_id"],
        )
        if not plan:
            _log_mpesa_callback("reject", reason="plan_not_found", checkout=checkout_masked)
            return json_response(_callback_ack())

        remaining = int(plan["total_price"]) - int(plan["deposit_paid"]) - int(plan["amount_paid"])
        if amount_cents > remaining or plan["status"] != "active":
            _log_mpesa_callback(
                "reject",
                reason="exceeds_remaining_or_inactive",
                checkout=checkout_masked,
                remaining_cents=str(max(remaining, 0)),
                plan_status=str(plan["status"]),
            )
            return json_response(_callback_ack())

        phone = str(cb.get("phone") or "")
        receipt_str = str(receipt)

        try:
            await d1.batch([
                (
                    "INSERT INTO payments "
                    "(amount, mpesa_transaction_id, plan_id, status, phone, mpesa_receipt_number) "
                    "SELECT ?, ?, ?, 'completed', ?, ? "
                    "WHERE EXISTS ("
                    "  SELECT 1 FROM mpesa_stk_requests s "
                    "  JOIN installment_plans p ON p.id = s.plan_id "
                    "  WHERE s.id = ? AND s.status = 'pending' "
                    "    AND p.id = ? AND p.status = 'active' "
                    "    AND (p.total_price - p.deposit_paid - p.amount_paid) >= ?"
                    ")",
                    [
                        amount_cents, checkout_request_id, stk["plan_id"], phone, receipt_str,
                        stk["id"], stk["plan_id"], amount_cents,
                    ],
                ),
                (
                    "UPDATE installment_plans SET amount_paid = amount_paid + ? "
                    "WHERE id = ? AND status = 'active' "
                    "AND (total_price - deposit_paid - amount_paid) >= ? "
                    "AND EXISTS (SELECT 1 FROM mpesa_stk_requests WHERE id = ? AND status = 'pending') "
                    "AND EXISTS (SELECT 1 FROM payments WHERE mpesa_receipt_number = ? AND plan_id = ?)",
                    [amount_cents, stk["plan_id"], amount_cents, stk["id"], receipt_str, stk["plan_id"]],
                ),
                (
                    "UPDATE installment_plans SET status = 'completed' "
                    "WHERE id = ? AND status = 'active' "
                    "AND (total_price - deposit_paid - amount_paid) <= 0 "
                    "AND EXISTS (SELECT 1 FROM payments WHERE mpesa_receipt_number = ? AND plan_id = ?)",
                    [stk["plan_id"], receipt_str, stk["plan_id"]],
                ),
                (
                    "UPDATE mpesa_stk_requests SET status = 'completed', processed_at = ? "
                    "WHERE id = ? AND status = 'pending' "
                    "AND EXISTS (SELECT 1 FROM payments WHERE mpesa_receipt_number = ? AND plan_id = ?)",
                    [now, stk["id"], receipt_str, stk["plan_id"]],
                ),
            ])
        except Exception as e:
            msg = str(e).lower()
            if "unique" in msg and "receipt" in msg:
                _log_mpesa_callback("noop", reason="duplicate_receipt_race", checkout=checkout_masked)
            else:
                _log_mpesa_callback("error", reason="batch_failed", checkout=checkout_masked)
            return json_response(_callback_ack())

        _log_mpesa_callback("completed", checkout=checkout_masked)
        return json_response(_callback_ack())

    except Exception as e:
        _log_mpesa_callback("error", reason=type(e).__name__)
        return json_response(_callback_ack())
