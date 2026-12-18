"""Webhook signature checks.

Three schemes, because three senders:
  - our own lead webhook: X-Leadpipe-Timestamp + X-Leadpipe-Signature (sha256=<hex>)
  - Stripe: Stripe-Signature: t=...,v1=...
  - Twilio: X-Twilio-Signature, HMAC-SHA1 over url + sorted form params (Twilio's
    choice, not ours)

All comparisons go through hmac.compare_digest.
"""

import base64
import hashlib
import hmac
import time


class BadSignature(Exception):
    pass


def _hmac256(secret: str, msg: bytes) -> str:
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def _check_age(ts: str, tolerance: int, now: float | None) -> None:
    try:
        t = int(ts)
    except (TypeError, ValueError):
        raise BadSignature("bad timestamp") from None
    if abs((now or time.time()) - t) > tolerance:
        raise BadSignature("timestamp outside tolerance")


def sign_lead(secret: str, body: bytes, ts: int) -> str:
    return "sha256=" + _hmac256(secret, f"{ts}.".encode() + body)


def verify_lead(secret: str, body: bytes, ts: str, sig: str,
                tolerance: int = 300, now: float | None = None) -> None:
    _check_age(ts, tolerance, now)
    expected = sign_lead(secret, body, int(ts))
    if not sig or not hmac.compare_digest(expected, sig):
        raise BadSignature("signature mismatch")


def sign_stripe(secret: str, body: bytes, ts: int) -> str:
    return f"t={ts},v1={_hmac256(secret, f'{ts}.'.encode() + body)}"


def verify_stripe(secret: str, body: bytes, header: str,
                  tolerance: int = 300, now: float | None = None) -> None:
    ts, sigs = None, []
    for part in (header or "").split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            ts = v
        elif k == "v1":
            sigs.append(v)  # there can be more than one during secret rotation
    if ts is None or not sigs:
        raise BadSignature("malformed Stripe-Signature")
    _check_age(ts, tolerance, now)
    expected = _hmac256(secret, f"{ts}.".encode() + body)
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        raise BadSignature("signature mismatch")


def sign_twilio(token: str, url: str, params: dict[str, str]) -> str:
    data = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def verify_twilio(token: str, url: str, params: dict[str, str], sig: str) -> None:
    if not sig or not hmac.compare_digest(sign_twilio(token, url, params), sig):
        raise BadSignature("signature mismatch")
