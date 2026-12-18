import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL", "postgresql://leadpipe:leadpipe@localhost:5434/leadpipe"))
    stripe_webhook_secret: str = field(default_factory=lambda: _env("STRIPE_WEBHOOK_SECRET"))
    twilio_auth_token: str = field(default_factory=lambda: _env("TWILIO_AUTH_TOKEN"))
    # Twilio signs the URL it called, so we need the public one, not request.url
    # (which is the internal address behind a proxy).
    public_base_url: str = field(default_factory=lambda: _env(
        "PUBLIC_BASE_URL", "http://localhost:8100"))

    resend_api_url: str = field(default_factory=lambda: _env(
        "RESEND_API_URL", "https://api.resend.com"))
    resend_api_key: str = field(default_factory=lambda: _env("RESEND_API_KEY"))
    twilio_api_url: str = field(default_factory=lambda: _env(
        "TWILIO_API_URL", "https://api.twilio.com"))
    twilio_account_sid: str = field(default_factory=lambda: _env("TWILIO_ACCOUNT_SID"))
    twilio_from: str = field(default_factory=lambda: _env("TWILIO_FROM"))
    crm_api_url: str = field(default_factory=lambda: _env("CRM_API_URL"))
    alert_webhook_url: str = field(default_factory=lambda: _env("ALERT_WEBHOOK_URL"))

    lease_seconds: int = int(_env("LEASE_SECONDS", "60"))
    webhook_tolerance_seconds: int = int(_env("WEBHOOK_TOLERANCE_SECONDS", "300"))


settings = Settings()
