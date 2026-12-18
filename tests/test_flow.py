from datetime import datetime
from zoneinfo import ZoneInfo

from leadpipe import handlers

from .conftest import drain, job_rows
from .helpers import post_lead

LEAD = {"id": "L1", "name": "Dana Ruiz", "email": "dana@example.com", "phone": "+15557654321",
        "source": "website"}


def test_new_lead_end_to_end(db, worker, fakes):
    post_lead("acme", LEAD)
    post_lead("acme", LEAD)  # form double-submit
    drain(worker)

    emails = fakes.log("resend")
    texts = fakes.log("twilio")
    assert [e["to"] for e in emails] == ["dana@example.com"]
    assert emails[0]["subject"] == "Thanks for reaching out to Acme Roofing"
    assert len(texts) == 1 and "Reply STOP" in texts[0]["body"]
    assert list(fakes.contacts()) == ["acme:L1"]

    followup = job_rows(db, status="queued")
    assert [j["kind"] for j in followup] == ["sms.send"]
    assert followup[0]["payload"]["template"] == "sms_followup"


def test_rate_limited_job_waits_for_retry_after(db, worker, fakes):
    fakes.faults(resend={"rate_limit_every": 1, "retry_after": 40})
    post_lead("acme", {**LEAD, "phone": None})
    drain(worker)
    job = job_rows(db, kind="email.send")[0]
    assert job["status"] == "queued"
    assert job["attempts"] == 0
    assert "429" in job["last_error"]
    secs = db.execute("select extract(epoch from run_after - now()) as s from jobs "
                      "where id = %s", (job["id"],)).fetchone()["s"]
    assert 35 < secs <= 40
    assert fakes.log("resend") == []


def test_provider_500s_retry_with_backoff_then_succeed(db, worker, fakes):
    fakes.faults(crm={"error_rate": 1.0})
    post_lead("acme", {**LEAD, "phone": None})
    drain(worker)
    job = job_rows(db, kind="crm.upsert")[0]
    assert job["status"] == "queued" and job["attempts"] == 1

    fakes.faults()
    db.execute("update jobs set run_after = now() where id = %s", (job["id"],))
    drain(worker)
    assert job_rows(db, kind="crm.upsert")[0]["status"] == "done"
    assert list(fakes.contacts()) == ["acme:L1"]


def test_permanent_error_goes_dead_and_alerts(db, worker, fakes, monkeypatch):
    monkeypatch.setitem(handlers.TEMPLATES, "welcome", ("{nope}", "x"))  # KeyError
    post_lead("acme", {**LEAD, "phone": None})
    drain(worker)
    assert job_rows(db, kind="email.send")[0]["status"] == "dead"
    assert any("is dead" in a["text"] for a in fakes.log("alerts"))


def test_quiet_hours():
    ny = ZoneInfo("America/New_York")
    at = lambda h, m=0: datetime(2026, 12, 18, h, m, tzinfo=ny)  # noqa: E731
    assert handlers._quiet_hours_wait("America/New_York", at(12)) == 0
    assert handlers._quiet_hours_wait("America/New_York", at(20, 59)) == 0
    assert handlers._quiet_hours_wait("America/New_York", at(21)) == 11 * 3600
    assert handlers._quiet_hours_wait("America/New_York", at(7, 30)) == 1800
    assert handlers._quiet_hours_wait("America/Los_Angeles", at(23)) == 0  # 8pm in LA
