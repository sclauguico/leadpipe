"""Minimal CRM adapter: upsert a contact by external id, move it between stages.

Written against a generic REST shape. Both calls are upserts keyed on our lead id,
so replaying them is harmless.
"""

from ..config import settings
from .http import request


def upsert_contact(client: str, lead: dict, idem_key: str) -> str:
    resp = request(
        "PUT", f"{settings.crm_api_url}/contacts/{client}:{lead['id']}", "crm",
        headers={"Idempotency-Key": idem_key},
        json={"name": lead.get("name"), "email": lead.get("email"),
              "phone": lead.get("phone"), "source": lead.get("source"), "stage": "new"},
    )
    return resp.json()["id"]


def set_stage(client: str, lead_id: str, stage: str, note: str, idem_key: str) -> str:
    resp = request(
        "PATCH", f"{settings.crm_api_url}/contacts/{client}:{lead_id}", "crm",
        headers={"Idempotency-Key": idem_key},
        json={"stage": stage, "note": note},
    )
    return resp.json()["id"]
