from ..config import settings
from .http import request


def send(to: str, from_: str, subject: str, text: str, idem_key: str) -> str:
    """Send through Resend. Returns the provider's message id.

    Resend dedupes on Idempotency-Key for 24h, so a retry after a timeout won't
    double-send.
    """
    resp = request(
        "POST", f"{settings.resend_api_url}/emails", "resend",
        headers={"Authorization": f"Bearer {settings.resend_api_key}",
                 "Idempotency-Key": idem_key},
        json={"from": from_, "to": [to], "subject": subject, "text": text},
    )
    return resp.json()["id"]
