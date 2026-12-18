import json
import time

from fastapi.testclient import TestClient

from leadpipe import signing
from leadpipe.api import app

client = TestClient(app)


def post_lead(slug: str, lead: dict, secret: str | None = None, ts: int | None = None,
              key: str | None = None):
    body = json.dumps(lead).encode()
    ts = ts or int(time.time())
    headers = {
        "content-type": "application/json",
        "x-leadpipe-timestamp": str(ts),
        "x-leadpipe-signature": signing.sign_lead(secret or f"{slug}-secret", body, ts),
    }
    if key:
        headers["idempotency-key"] = key
    return client.post(f"/hooks/leads/{slug}", content=body, headers=headers)


def post_stripe(event: dict, secret: str = "whsec_test"):
    body = json.dumps(event).encode()
    sig = signing.sign_stripe(secret, body, int(time.time()))
    return client.post("/hooks/stripe", content=body,
                       headers={"stripe-signature": sig, "content-type": "application/json"})


def post_sms(form: dict, token: str = "twilio_test"):
    sig = signing.sign_twilio(token, "https://hooks.example.test/hooks/twilio/sms", form)
    return client.post("/hooks/twilio/sms", data=form, headers={"x-twilio-signature": sig})


def stripe_event(eid: str, type_: str, obj: dict, created: int, client: str = "acme"):
    obj.setdefault("metadata", {}).setdefault("client", client)
    return {"id": eid, "type": type_, "created": created, "data": {"object": obj}}
