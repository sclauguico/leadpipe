from .conftest import job_rows
from .helpers import client, post_lead, post_sms, post_stripe, stripe_event

LEAD = {"id": "L1", "name": "Dana Ruiz", "email": "Dana@Example.com", "phone": "+15557654321"}


def test_lead_webhook_is_processed_once(db):
    r1 = post_lead("acme", LEAD)
    r2 = post_lead("acme", LEAD)
    assert r1.status_code == 202 and r1.json()["status"] == "accepted"
    assert r2.status_code == 202 and r2.json()["status"] == "duplicate"
    assert len(job_rows(db, kind="lead.received")) == 1


def test_idempotency_key_header_wins_over_body_id(db):
    post_lead("acme", LEAD, key="form-submit-abc")
    post_lead("acme", {**LEAD, "id": "L1-resubmitted"}, key="form-submit-abc")
    assert len(job_rows(db)) == 1


def test_same_lead_id_for_two_clients_is_two_leads(db):
    post_lead("acme", LEAD)
    post_lead("birch", LEAD)
    assert len(job_rows(db)) == 2


def test_lead_webhook_rejects_bad_signature_and_bad_body(db):
    assert post_lead("acme", LEAD, secret="nope").status_code == 401
    assert post_lead("acme", {"id": "x"}).status_code == 422
    assert post_lead("nobody", LEAD).status_code == 404
    assert job_rows(db) == []


def test_stripe_duplicate_and_unrouted(db):
    ev = stripe_event("evt_1", "payment_intent.succeeded", {"id": "pi_1", "amount": 500}, 100)
    assert post_stripe(ev).json()["status"] == "accepted"
    assert post_stripe(ev).json()["status"] == "duplicate"
    stray = stripe_event("evt_2", "payment_intent.succeeded", {"id": "pi_2"}, 100, client="zzz")
    assert post_stripe(stray).json()["status"] == "unrouted"
    assert post_stripe(ev, secret="whsec_wrong").status_code == 400
    assert len(job_rows(db)) == 1


def test_twilio_inbound_signed_and_deduped(db):
    form = {"MessageSid": "SM1", "From": "+15557654321", "To": "+15550001111", "Body": "STOP"}
    assert post_sms(form).status_code == 200
    assert post_sms(form).status_code == 200
    assert post_sms(form, token="wrong").status_code == 403
    assert len(job_rows(db, kind="sms.inbound")) == 1


def test_status_and_replay_auth(db):
    assert client.get("/status").json()["jobs"] == {}
    assert client.post("/jobs/1/replay").status_code == 401
    assert client.post("/jobs/999/replay",
                       headers={"authorization": "Bearer admin"}).status_code == 409
