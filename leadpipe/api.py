"""Webhook intake. Does as little as possible: verify, record, enqueue, return.

    uvicorn leadpipe.api:app --port 8100

Recording the event and enqueueing its job happen in one transaction, keyed on
(source, event_id). A redelivery hits the primary key and gets a 200 without
creating a second job.
"""

import json
import os

from fastapi import FastAPI, Header, HTTPException, Request, Response
from psycopg.types.json import Jsonb

from . import ledger, ops, signing
from .config import settings
from .db import tx

app = FastAPI(title="leadpipe", docs_url=None, redoc_url=None)
app.include_router(ops.router)
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")


def _record(conn, source: str, event_id: str, client: str | None, payload: dict) -> bool:
    row = conn.execute(
        "insert into inbound_events (source, event_id, client_slug, payload) "
        "values (%s, %s, %s, %s) on conflict do nothing returning event_id",
        (source, event_id, client, Jsonb(payload)),
    ).fetchone()
    return row is not None


@app.post("/hooks/leads/{client}", status_code=202)
async def lead_hook(
    client: str,
    request: Request,
    x_leadpipe_timestamp: str = Header(""),
    x_leadpipe_signature: str = Header(""),
    idempotency_key: str = Header(""),
):
    body = await request.body()
    with tx() as conn:
        c = conn.execute("select webhook_secret from clients where slug = %s",
                         (client,)).fetchone()
    if c is None:
        raise HTTPException(404, "unknown client")
    try:
        signing.verify_lead(c["webhook_secret"], body, x_leadpipe_timestamp,
                            x_leadpipe_signature, settings.webhook_tolerance_seconds)
    except signing.BadSignature as e:
        raise HTTPException(401, str(e)) from None

    try:
        lead = json.loads(body)
    except ValueError:
        raise HTTPException(400, "body is not json") from None
    if not isinstance(lead, dict) or not lead.get("id"):
        raise HTTPException(422, "lead.id is required")
    if not (lead.get("email") or lead.get("phone")):
        raise HTTPException(422, "need an email or a phone")
    lead["id"] = str(lead["id"])
    event_id = idempotency_key or lead["id"]

    with tx() as conn:
        if not _record(conn, "lead", f"{client}:{event_id}", client, lead):
            return {"status": "duplicate"}
        job_id = ledger.enqueue(conn, client, "lead.received", f"lead:{client}:{event_id}",
                                {"lead": lead})
    return {"status": "accepted", "job_id": job_id}


@app.post("/hooks/stripe")
async def stripe_hook(request: Request, stripe_signature: str = Header("")):
    body = await request.body()
    try:
        signing.verify_stripe(settings.stripe_webhook_secret, body, stripe_signature,
                              settings.webhook_tolerance_seconds)
    except signing.BadSignature as e:
        raise HTTPException(400, str(e)) from None
    event = json.loads(body)
    meta = (event.get("data", {}).get("object", {}) or {}).get("metadata") or {}
    client = meta.get("client")
    with tx() as conn:
        known = client and conn.execute("select 1 from clients where slug = %s",
                                        (client,)).fetchone()
        if not _record(conn, "stripe", event["id"], client if known else None, event):
            return {"status": "duplicate"}
        if not known:
            # Keep it (so it shows up in the event log) but there's nothing to route it to.
            # Returning 2xx stops Stripe retrying something that will never work.
            return {"status": "unrouted"}
        ledger.enqueue(conn, client, "stripe.event", f"stripe:{event['id']}", {"event": event})
    return {"status": "accepted"}


EMPTY_TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'


@app.post("/hooks/twilio/sms")
async def twilio_sms(request: Request, x_twilio_signature: str = Header("")):
    form = {k: str(v) for k, v in (await request.form()).items()}
    url = settings.public_base_url.rstrip("/") + request.url.path
    try:
        signing.verify_twilio(settings.twilio_auth_token, url, form, x_twilio_signature)
    except signing.BadSignature as e:
        raise HTTPException(403, str(e)) from None
    sid = form.get("MessageSid")
    if not sid or not form.get("From"):
        raise HTTPException(400, "missing MessageSid/From")
    with tx() as conn:
        c = conn.execute("select slug from clients where sms_number = %s",
                         (form.get("To"),)).fetchone()
        client = c["slug"] if c else None
        if _record(conn, "twilio", sid, client, form) and client:
            ledger.enqueue(conn, client, "sms.inbound", f"sms-in:{sid}", form)
    return Response(EMPTY_TWIML, media_type="application/xml")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    try:
        with tx() as conn:
            conn.execute("select 1")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"db: {e}") from None
    return {"ok": True}


@app.get("/status")
def status():
    with tx() as conn:
        jobs = conn.execute(
            "select status::text, count(*) as n from jobs group by 1 order by 1").fetchall()
        workers = conn.execute(
            "select worker_id, host, pid, current_job, "
            "extract(epoch from now() - beat_at)::int as seconds_since_beat "
            "from heartbeats order by worker_id").fetchall()
        oldest = conn.execute(
            "select extract(epoch from now() - min(run_after))::int as s from jobs "
            "where status = 'queued' and run_after <= now()").fetchone()["s"]
    return {"jobs": {r["status"]: r["n"] for r in jobs}, "workers": workers,
            "oldest_due_seconds": oldest or 0}


def _admin(authorization: str) -> None:
    if not ADMIN_TOKEN or authorization != f"Bearer {ADMIN_TOKEN}":
        raise HTTPException(401)


@app.post("/jobs/{job_id}/replay")
def replay(job_id: int, not_sent: bool = False, authorization: str = Header("")):
    _admin(authorization)
    with tx() as conn:
        if not ledger.requeue(conn, job_id, not_sent=not_sent):
            raise HTTPException(409, "job is not dead or held")
    return {"status": "requeued"}


@app.post("/jobs/{job_id}/resolve")
def resolve(job_id: int, note: str = "confirmed sent in provider log",
            authorization: str = Header("")):
    _admin(authorization)
    with tx() as conn:
        if not ledger.mark_done(conn, job_id, note):
            raise HTTPException(409, "job is not held")
    return {"status": "done"}
