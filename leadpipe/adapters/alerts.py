from ..config import settings
from .http import request


def post(text: str) -> None:
    """Slack-compatible incoming webhook. No-op if not configured."""
    if not settings.alert_webhook_url:
        print(f"ALERT (no webhook configured): {text}", flush=True)
        return
    request("POST", settings.alert_webhook_url, "alerts", json={"text": text})
