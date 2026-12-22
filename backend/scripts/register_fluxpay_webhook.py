#!/usr/bin/env python3
"""Register/update FluxPay webhook for Lipa Pole Pole.

Usage:
  FLUXPAY_BASE_URL=https://fluxpay-backend.onrender.com \
  FLUXPAY_API_KEY=... FLUXPAY_API_SECRET=... \
  python backend/scripts/register_fluxpay_webhook.py --url https://<worker-domain>/api/v1/payments/fluxpay/webhook

Prints the webhook secret ONCE (store as FLUXPAY_WEBHOOK_SECRET).
"""
import argparse
import json
import os
import sys
import urllib.request

API_URL = os.environ.get("FLUXPAY_BASE_URL", "https://fluxpay-backend.onrender.com").rstrip("/")
API_KEY = os.environ.get("FLUXPAY_API_KEY", "")
API_SECRET = os.environ.get("FLUXPAY_API_SECRET", "")
NAME = "Lipa Pole Pole"
EVENTS = ["payment.success", "payment.failed"]


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(
        f"{API_URL}{path}",
        data=data,
        method=method,
        headers={
            "X-API-Key": API_KEY,
            "X-API-Secret": API_SECRET,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        print(e.read().decode(), file=sys.stderr)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True, help="Public webhook URL")
    parser.add_argument("--delete-existing", action="store_true")
    args = parser.parse_args()
    if not API_KEY or not API_SECRET:
        sys.exit("FLUXPAY_API_KEY and FLUXPAY_API_SECRET required")

    existing = req("GET", "/api/v1/webhooks")
    data = existing.get("data") or []
    items = data if isinstance(data, list) else data.get("items", [])
    for item in items:
        if item.get("name") == NAME and args.delete_existing:
            req("DELETE", f"/api/v1/webhooks/{item['id']}")
            print(f"deleted {item['id']}")

    created = req("POST", "/api/v1/webhooks", {"name": NAME, "url": args.url, "events": EVENTS})
    print(json.dumps(created, indent=2))
    secret = ((created.get("data") or {}).get("secret"))
    if secret:
        print("\nFLUXPAY_WEBHOOK_SECRET=" + secret)


if __name__ == "__main__":
    main()
