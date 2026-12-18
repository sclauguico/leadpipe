"""Crash between "provider accepted it" and "we recorded that"."""

import pytest

from leadpipe import effects, ledger

from .conftest import drain, job_rows
from .helpers import post_lead

LEAD = {"id": "L1", "name": "Dana", "email": "dana@example.com", "phone": "+15557654321"}


class Crash(BaseException):
    """BaseException so the worker's `except Exception` doesn't swallow it, like a kill."""


@pytest.fixture
def crash_after_send(monkeypatch):
    real = effects.finish
    state = {"armed": set()}

    def finish(conn, job, provider_id):
        if job["kind"] in state["armed"]:
            state["armed"].discard(job["kind"])
            raise Crash()
        return real(conn, job, provider_id)

    monkeypatch.setattr(effects, "finish", finish)
    return state


def _expire_leases(db):
    db.execute("update jobs set lease_until = now() - interval '1s' where status = 'running'")


def test_email_resent_after_crash_is_deduped_by_provider(db, worker, fakes, crash_after_send):
    crash_after_send["armed"].add("email.send")
    post_lead("acme", {**LEAD, "phone": None})
    with pytest.raises(Crash):
        drain(worker)
    worker.unlock("acme")  # the "dead" process would have dropped this

    assert len(fakes.log("resend")) == 1
    assert job_rows(db, kind="email.send")[0]["status"] == "running"

    _expire_leases(db)
    drain(worker)
    job = job_rows(db, kind="email.send")[0]
    assert job["status"] == "done" and job["attempts"] == 2
    assert len(fakes.log("resend")) == 1  # same Idempotency-Key, no second email


def test_sms_after_crash_is_held_not_resent(db, worker, fakes, crash_after_send):
    crash_after_send["armed"].add("sms.send")
    post_lead("acme", {**LEAD, "email": None})
    with pytest.raises(Crash):
        drain(worker)
    worker.unlock("acme")
    _expire_leases(db)
    drain(worker)

    first = [j for j in job_rows(db, kind="sms.send") if j["payload"]["template"] == "sms_first"]
    assert first[0]["status"] == "held"
    assert len(fakes.log("twilio")) == 1
    assert any("held" in a["text"] for a in fakes.log("alerts"))

    # someone checks Twilio's log, sees it went out, closes it
    assert ledger.mark_done(db, first[0]["id"], "seen in twilio console")
    assert job_rows(db, id=first[0]["id"])[0]["status"] == "done"


def test_held_sms_can_be_resent_when_confirmed_not_sent(db, worker, fakes, crash_after_send):
    crash_after_send["armed"].add("sms.send")
    post_lead("acme", {**LEAD, "email": None})
    with pytest.raises(Crash):
        drain(worker)
    worker.unlock("acme")
    _expire_leases(db)
    drain(worker)
    held = job_rows(db, status="held")[0]

    assert ledger.requeue(db, held["id"], not_sent=True)
    drain(worker)
    assert job_rows(db, id=held["id"])[0]["status"] == "done"
    assert len(fakes.log("twilio")) == 2  # we were told it didn't go out


def test_rejected_sms_retries_normally(db, worker, fakes):
    # a 503 means Twilio never created the message, so retrying is safe
    fakes.faults(twilio={"error_rate": 1.0})
    post_lead("acme", {**LEAD, "email": None})
    drain(worker)
    fakes.faults()
    db.execute("update jobs set run_after = now() where status = 'queued' "
               "and payload->>'template' = 'sms_first'")
    drain(worker)
    first = [j for j in job_rows(db, kind="sms.send") if j["payload"]["template"] == "sms_first"]
    assert first[0]["status"] == "done"
    assert len(fakes.log("twilio")) == 1
