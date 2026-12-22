import hashlib
import hmac
import json
from typing import Any

from js import AbortError, AbortSignal, Object, fetch
from pyodide.ffi import to_js as _to_js

from services.mpesa import MpesaError, MpesaTimeoutError, _daraja_fetch, _format_phone


def _js(obj: Any) -> Any:
    return _to_js(obj, dict_converter=Object.fromEntries)


def _normalize_base_url(base_url: str) -> str:
    return (base_url or "https://fluxpay-backend.onrender.com").strip().rstrip("/")


def _headers(api_key: str, api_secret: str, idempotency_key: str | None = None) -> dict[str, str]:
    headers = {
        "X-API-Key": api_key,
        "X-API-Secret": api_secret,
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    return headers


async def _flux_fetch(url: str, options: dict[str, Any], timeout_seconds: int, operation: str):
    # Reuse the same fetch/timeout/abort behavior used for Daraja calls.
    return await _daraja_fetch(url, options, timeout_seconds, operation)


def _parse_json(text: str, operation: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except Exception as exc:
        raise MpesaError(f"{operation} failed") from exc
    if not isinstance(data, dict):
        raise MpesaError(f"{operation} failed")
    return data


async def initiate_stk_push(
    *,
    api_key: str,
    api_secret: str,
    base_url: str,
    amount_ksh: int,
    phone: str,
    reference: str,
    description: str,
    idempotency_key: str,
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    url = f"{_normalize_base_url(base_url)}/api/v1/payments"
    payload = {
        "amount": int(amount_ksh),
        "phoneNumber": _format_phone(phone),
        "reference": reference,
        "description": description,
    }
    response = await _flux_fetch(
        url,
        {
            "method": "POST",
            "headers": _headers(api_key, api_secret, idempotency_key),
            "body": json.dumps(payload),
        },
        timeout_seconds,
        "FluxPay STK request",
    )
    text = await response.text()
    data = _parse_json(text, "FluxPay STK request") if text else {}
    if not response.ok or not data.get("success"):
        detail = data.get("detail") or data.get("message") or f"HTTP {response.status}"
        raise MpesaError(f"FluxPay STK request failed: {detail}")

    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    checkout_request_id = inner.get("checkoutRequestId") or inner.get("checkout_request_id")
    if not checkout_request_id:
        raise MpesaError("FluxPay STK request failed: missing checkoutRequestId")
    return {
        "checkout_request_id": str(checkout_request_id),
        "reference": inner.get("reference") or reference,
        "status": inner.get("status") or "PENDING",
        "raw": data,
    }


async def get_payment_status(
    *,
    api_key: str,
    api_secret: str,
    base_url: str,
    checkout_request_id: str,
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    # Consumer gateway status endpoint (NOT /api/mpesa/status/...).
    url = f"{_normalize_base_url(base_url)}/api/v1/payments/{checkout_request_id}"
    response = await _flux_fetch(
        url,
        {
            "method": "GET",
            "headers": _headers(api_key, api_secret),
        },
        timeout_seconds,
        "FluxPay status request",
    )
    text = await response.text()
    data = _parse_json(text, "FluxPay status request") if text else {}
    if not response.ok or not data.get("success"):
        detail = data.get("detail") or data.get("message") or f"HTTP {response.status}"
        raise MpesaError(f"FluxPay status request failed: {detail}")
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    return {
        "status": str(inner.get("status") or "").upper(),
        "checkout_request_id": inner.get("checkoutRequestId") or inner.get("checkout_request_id") or checkout_request_id,
        "reference": inner.get("reference"),
        "mpesa_receipt_number": inner.get("mpesaReceiptNo") or inner.get("mpesa_receipt_no"),
        "failure_reason": inner.get("failureReason") or inner.get("resultDesc") or inner.get("result_desc"),
        "amount": inner.get("amount") or inner.get("amountKes") or inner.get("amount_kes"),
        "raw": data,
    }


def verify_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    if not secret or not signature_header:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    # Constant-time compare; accept exact hex string.
    return hmac.compare_digest(expected, signature_header.strip())


def normalize_phone(phone: str) -> str:
    return _format_phone(phone)
