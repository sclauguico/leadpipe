from ..config import settings
from .http import request

# Twilio has no idempotency key on Messages. See effects.py for how that's handled.
IDEMPOTENT = False


def send(to: str, body: str) -> str:
    sid = settings.twilio_account_sid
    resp = request(
        "POST", f"{settings.twilio_api_url}/2010-04-01/Accounts/{sid}/Messages.json", "twilio",
        auth=(sid, settings.twilio_auth_token),
        data={"To": to, "From": settings.twilio_from, "Body": body},
    )
    return resp.json()["sid"]
