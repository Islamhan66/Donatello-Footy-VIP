"""Crypto Pay transport and validation for invoices created by the server."""
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import os
from urllib.parse import urlparse

import requests

BASE_URL = "https://pay.crypt.bot/api"
CHECKOUT_HOSTS = {"t.me", "pay.crypt.bot", "app.crypt.bot"}


def request_crypto(method, **params):
    try:
        response = requests.get(
            f"{BASE_URL}/{method}", params=params,
            headers={"Crypto-Pay-API-Token": os.environ["CRYPTO_PAY_API_TOKEN"]}, timeout=10,
        )
        payload = response.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("Crypto Pay response unavailable") from None
    if not response.ok or not payload.get("ok"):
        raise RuntimeError(f"Crypto Pay {method} failed: HTTP {response.status_code}")
    return payload["result"]


def price_usd():
    value = Decimal(os.environ.get("CRYPTO_PRICE_USD", "5"))
    if not value.is_finite() or value <= 0:
        raise ValueError("Invalid crypto invoice amount")
    return format(value.quantize(Decimal("0.01")), "f")


def create_invoice(payload, amount):
    return request_crypto(
        "createInvoice", currency_type="fiat", fiat="USD", amount=amount,
        description="Donatello Football AI — 24-hour VIP",
        payload=payload, expires_in=3600, allow_comments="false",
    )


def invoice_url(invoice):
    for field in ("web_app_invoice_url", "bot_invoice_url", "pay_url"):
        url = invoice.get(field)
        if not isinstance(url, str):
            continue
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname in CHECKOUT_HOSTS:
            return url
    raise RuntimeError("Crypto Pay returned no checkout URL")


def invoice_paid(invoice, amount, payload):
    try:
        return (invoice.get("status") == "paid" and invoice.get("currency_type") == "fiat"
                and invoice.get("fiat") == "USD" and Decimal(str(invoice["amount"])) == Decimal(amount)
                and hmac.compare_digest(str(invoice.get("payload", "")).encode(), payload.encode()))
    except (KeyError, InvalidOperation, TypeError):
        return False


def valid_signature(body, supplied):
    token = os.environ.get("CRYPTO_PAY_API_TOKEN")
    if not token or not supplied:
        return False
    key = hashlib.sha256(token.encode()).digest()
    expected = hmac.new(key, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), supplied.encode())
