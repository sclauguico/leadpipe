"""Job handlers, one per job kind.

Handlers that only touch our own database do their writes and `ledger.complete`
in one transaction, so they're exactly-once for free. Handlers that call out go
through effects.run_once.
"""

import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg import Connection

from . import effects, ledger
from .adapters import alerts, crm, mail, sms
from .db import tx

FOLLOWUP_DELAY_S = float(os.environ.get("FOLLOWUP_DELAY_S", 24 * 3600))

# Carrier/CTIA standard keywords. Twilio's own opt-out handling also catches
# these, but we keep our own list so a send never even gets attempted.
STOP_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
START_WORDS = {"START", "UNSTOP", "YES"}
HELP_WORDS = {"HELP", "INFO"}

TEMPLATES = {
    "welcome": (
        "Thanks for reaching out to {client}",
        "Hi {first},\n\nThanks for getting in touch with {client}. Someone from the team "
        "will reply today. If it's urgent, just reply to this email.\n\n{client}",
    ),
    "sms_first": "Hi {first}, it's {client}. Got your request, we'll be in touch today. "
                 "Reply STOP to opt out.",
    "sms_followup": "Hi {first}, {client} here, following up on your request. "
                    "Want to book a quick call? Reply with a good time.",
    "dispute": "Payment {stripe_id} for {client} was disputed ({reason}). Evidence is due "
               "in the Stripe dashboard.",
}


class Skip(Exception):
    """Job doesn't need doing any more (opted out, human took over...)."""


class Defer(Exception):
    def __init__(self, seconds: float, reason: str):
        super().__init__(reason)
        self.seconds = seconds


def _key(*parts) -> str:
    return ":".join(str(p) for p in parts)


def _lead(conn: Connection, client: str, lead_id: str) -> dict:
    row = conn.execute(
        "select l.*, c.name as client_name, c.from_email from leads l "
        "join clients c on c.slug = l.client_slug where l.client_slug = %s and l.id = %s",
        (client, lead_id),
    ).fetchone()
    if row is None:
        raise LookupError(f"lead {client}/{lead_id} not found")
    return row


def _opted_out(conn: Connection, client: str, channel: str, address: str | None) -> bool:
    if not address:
        return True
    return conn.execute(
        "select 1 from opt_outs where client_slug = %s and channel = %s and address = %s",
        (client, channel, address.lower() if channel == "email" else address),
    ).fetchone() is not None


def _fmt(lead: dict) -> dict:
    return {"first": (lead["name"] or "there").split()[0], "client": lead["client_name"]}



def lead_received(job: dict) -> None:
    c, lead = job["client_slug"], job["payload"]["lead"]
    with tx() as conn:
        conn.execute(
            """
            insert into leads (id, client_slug, email, phone, name, source, tz)
            values (%(id)s, %(c)s, lower(%(email)s), %(phone)s, %(name)s, %(source)s,
                    coalesce(%(tz)s, 'America/New_York'))
            on conflict (client_slug, id) do nothing
            """,
            {"c": c, "tz": None, "email": None, "phone": None, "name": None, "source": None,
             **lead},
        )
        lid = lead["id"]
        ledger.enqueue(conn, c, "crm.upsert", _key("crm", c, lid), {"lead_id": lid})
        if lead.get("email"):
            ledger.enqueue(conn, c, "email.send", _key("email", c, lid, "welcome"),
                           {"lead_id": lid, "template": "welcome"})
        if lead.get("phone"):
            ledger.enqueue(conn, c, "sms.send", _key("sms", c, lid, "first"),
                           {"lead_id": lid, "template": "sms_first"})
            ledger.enqueue(conn, c, "sms.send", _key("sms", c, lid, "followup"),
                           {"lead_id": lid, "template": "sms_followup"},
                           delay_s=FOLLOWUP_DELAY_S)
        ledger.complete(conn, job)


def crm_upsert(job: dict) -> None:
    c = job["client_slug"]
    with tx() as conn:
        lead = _lead(conn, c, job["payload"]["lead_id"])
    effects.run_once(tx, job, "crm", True, lambda: crm.upsert_contact(c, lead, job["idem_key"]))


def crm_stage(job: dict) -> None:
    p = job["payload"]
    effects.run_once(tx, job, "crm", True, lambda: crm.set_stage(
        job["client_slug"], p["lead_id"], p["stage"], p.get("note", ""), job["idem_key"]))


def email_send(job: dict) -> None:
    c, p = job["client_slug"], job["payload"]
    with tx() as conn:
        lead = _lead(conn, c, p["lead_id"])
        if _opted_out(conn, c, "email", lead["email"]):
            raise Skip("email opted out")
    subject, body = TEMPLATES[p["template"]]
    f = _fmt(lead)
    effects.run_once(tx, job, "resend", True, lambda: mail.send(
        lead["email"], lead["from_email"], subject.format(**f), body.format(**f), job["idem_key"]))


def _quiet_hours_wait(tz: str, now: datetime | None = None) -> float:
    """Seconds until 8am in the lead's timezone if it's currently 9pm-8am there."""
    local = (now or datetime.now(ZoneInfo("UTC"))).astimezone(ZoneInfo(tz))
    if 8 <= local.hour < 21:
        return 0
    nxt = local.replace(hour=8, minute=0, second=0, microsecond=0)
    if local.hour >= 21:
        nxt += timedelta(days=1)
    return (nxt - local).total_seconds()


def sms_send(job: dict) -> None:
    c, p = job["client_slug"], job["payload"]
    with tx() as conn:
        lead = _lead(conn, c, p["lead_id"])
        if _opted_out(conn, c, "sms", lead["phone"]):
            raise Skip("sms opted out")
        if lead["human_owner"]:
            raise Skip("a person has taken over this conversation")
    wait = _quiet_hours_wait(lead["tz"])
    if wait:
        raise Defer(wait, f"quiet hours in {lead['tz']}")
    text = TEMPLATES[p["template"]].format(**_fmt(lead))
    effects.run_once(tx, job, "twilio", sms.IDEMPOTENT, lambda: sms.send(lead["phone"], text))



def sms_inbound(job: dict) -> None:
    c, p = job["client_slug"], job["payload"]
    phone, body = p["From"], (p.get("Body") or "").strip()
    word = body.upper().strip(" .!")
    with tx() as conn:
        if word in STOP_WORDS:
            conn.execute(
                "insert into opt_outs (client_slug, channel, address, keyword) "
                "values (%s, 'sms', %s, %s) on conflict do nothing",
                (c, phone, word),
            )
            # anything already queued for this number is dead now
            conn.execute(
                "update jobs set status = 'cancelled', last_error = 'recipient opted out' "
                "where client_slug = %s and kind = 'sms.send' and status = 'queued' "
                "and payload->>'lead_id' in (select id from leads where client_slug = %s "
                "and phone = %s)",
                (c, c, phone),
            )
        elif word in START_WORDS:
            conn.execute(
                "delete from opt_outs where client_slug = %s and channel = 'sms' and address = %s",
                (c, phone),
            )
        elif word in HELP_WORDS:
            pass  # Twilio answers HELP with the campaign's help message
        else:
            # A real reply. Stop the automated sequence and hand it to a person.
            leads = conn.execute(
                "update leads set human_owner = true where client_slug = %s and phone = %s "
                "returning id",
                (c, phone),
            ).fetchall()
            for lead in leads:
                conn.execute(
                    "update jobs set status = 'cancelled', last_error = 'handed to a person' "
                    "where client_slug = %s and kind = 'sms.send' and status = 'queued' "
                    "and payload->>'lead_id' = %s",
                    (c, lead["id"]),
                )
                ledger.enqueue(conn, c, "crm.stage", _key("crm-stage", c, lead["id"], job["id"]),
                               {"lead_id": lead["id"], "stage": "replied",
                                "note": f"SMS reply: {body[:500]}"})
            ledger.enqueue(conn, c, "alert.send", _key("alert", job["idem_key"]),
                           {"text": f"[{c}] SMS reply from {phone[-4:].rjust(len(phone), '*')}"
                                    f" needs a person: {body[:200]}"})
        ledger.complete(conn, job, {"keyword": word if len(word) < 12 else None})



# A payment can only move "forward" through these. Stops a late
# payment_intent.succeeded from undoing a refund that was processed first.
_RANK = {"pending": 0, "failed": 1, "paid": 2, "partially_refunded": 3, "refunded": 4,
         "disputed": 5, "dispute_won": 6, "dispute_lost": 6}


def _apply_stripe(event: dict) -> tuple[str, str, str, int, int, str | None] | None:
    t, o = event["type"], event["data"]["object"]
    meta = o.get("metadata") or {}
    lead = meta.get("lead_id")
    if t == "checkout.session.completed":
        return (o.get("payment_intent") or o["id"], "payment", "paid",
                o.get("amount_total") or 0, 0, lead)
    if t == "payment_intent.succeeded":
        return o["id"], "payment", "paid", o.get("amount_received") or o.get("amount", 0), 0, lead
    if t == "payment_intent.payment_failed":
        return o["id"], "payment", "failed", o.get("amount", 0), 0, lead
    if t == "charge.refunded":
        full = o.get("amount_refunded", 0) >= o.get("amount", 0)
        return (o["payment_intent"], "payment", "refunded" if full else "partially_refunded",
                o.get("amount", 0), o.get("amount_refunded", 0), lead)
    if t == "charge.dispute.created":
        return o["payment_intent"], "payment", "disputed", o.get("amount", 0), 0, lead
    if t == "charge.dispute.closed":
        status = "dispute_won" if o.get("status") == "won" else "dispute_lost"
        return o["payment_intent"], "payment", status, o.get("amount", 0), 0, lead
    if t == "customer.subscription.updated":
        status = "cancelling" if o.get("cancel_at_period_end") else "active"
        return o["id"], "subscription", status, 0, 0, lead
    if t == "customer.subscription.deleted":
        return o["id"], "subscription", "cancelled", 0, 0, lead
    return None


def _stale(kind: str, status: str, at: datetime, cur: dict) -> bool:
    # Subscriptions can legitimately go back and forth (cancel, then un-cancel), so
    # only event time matters. Payments only move forward.
    if kind == "subscription":
        return at < cur["last_event_at"]
    new, old = _RANK[status], _RANK[cur["status"]]
    return new < old or (new == old and at < cur["last_event_at"])


STAGE_FOR = {"paid": "won", "refunded": "refunded", "disputed": "disputed",
             "dispute_lost": "refunded", "cancelled": "churned", "failed": "payment_failed"}


def stripe_event(job: dict) -> None:
    c, event = job["client_slug"], job["payload"]["event"]
    parsed = _apply_stripe(event)
    with tx() as conn:
        if parsed is None:
            ledger.complete(conn, job, {"ignored": event["type"]})
            return
        sid, kind, status, amount, refunded, lead_id = parsed
        at = datetime.fromtimestamp(event["created"], ZoneInfo("UTC"))
        cur = conn.execute("select * from payments where stripe_id = %s for update",
                           (sid,)).fetchone()
        if cur and _stale(kind, status, at, cur):
            ledger.complete(conn, job, {"stale": True, "kept": cur["status"]})
            return
        conn.execute(
            """
            insert into payments (stripe_id, client_slug, lead_id, kind, status, amount_cents,
                                  refunded_cents, last_event_at)
            values (%s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (stripe_id) do update set status = excluded.status,
                amount_cents = greatest(payments.amount_cents, excluded.amount_cents),
                refunded_cents = greatest(payments.refunded_cents, excluded.refunded_cents),
                lead_id = coalesce(payments.lead_id, excluded.lead_id),
                last_event_at = greatest(payments.last_event_at, excluded.last_event_at),
                updated_at = now()
            """,
            (sid, c, lead_id, kind, status, amount, refunded, at),
        )
        lead_id = lead_id or (cur or {}).get("lead_id")
        if lead_id and status in STAGE_FOR:
            ledger.enqueue(conn, c, "crm.stage", _key("crm-stage", c, lead_id, event["id"]),
                           {"lead_id": lead_id, "stage": STAGE_FOR[status],
                            "note": f"stripe {event['type']} {sid}"})
        if status == "disputed":
            client_name = conn.execute("select name from clients where slug = %s",
                                       (c,)).fetchone()["name"]
            text = TEMPLATES["dispute"].format(stripe_id=sid, client=client_name,
                                               reason=event["data"]["object"].get("reason", "?"))
            ledger.enqueue(conn, c, "alert.send", _key("alert", event["id"]), {"text": text})
        ledger.complete(conn, job, {"stripe_id": sid, "status": status})


def alert_send(job: dict) -> None:
    # a duplicate alert after a crash is fine, so treat it as idempotent
    def call():
        alerts.post(job["payload"]["text"])
        return "posted"
    effects.run_once(tx, job, "alerts", True, call)


HANDLERS = {
    "lead.received": lead_received,
    "crm.upsert": crm_upsert,
    "crm.stage": crm_stage,
    "email.send": email_send,
    "sms.send": sms_send,
    "sms.inbound": sms_inbound,
    "stripe.event": stripe_event,
    "alert.send": alert_send,
}
