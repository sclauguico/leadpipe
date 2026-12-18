from .conftest import drain, job_rows
from .helpers import post_lead, post_sms

LEAD = {"id": "L1", "name": "Dana", "phone": "+15557654321"}


def sms(sid, body):
    return post_sms({"MessageSid": sid, "From": "+15557654321", "To": "+15550001111",
                     "Body": body})


def _followup(db):
    return [j for j in job_rows(db, kind="sms.send")
            if j["payload"]["template"] == "sms_followup"][0]


def test_stop_cancels_queued_texts_and_blocks_new_ones(db, worker, fakes):
    post_lead("acme", LEAD)
    drain(worker)
    sms("SM1", " stop ")
    drain(worker)
    assert _followup(db)["status"] == "cancelled"
    assert db.execute("select keyword from opt_outs").fetchone()["keyword"] == "STOP"

    # a new lead with the same number: nothing goes out
    post_lead("acme", {**LEAD, "id": "L2"})
    drain(worker)
    assert len(fakes.log("twilio")) == 1
    skipped = [j for j in job_rows(db, kind="sms.send") if j["payload"]["lead_id"] == "L2"]
    assert any(j["result"] == {"skipped": "sms opted out"} for j in skipped)


def test_opt_out_is_per_client(db, worker, fakes):
    sms("SM1", "STOP")
    drain(worker)
    post_lead("birch", LEAD)
    drain(worker)
    assert len(fakes.log("twilio")) == 1


def test_start_resubscribes(db, worker, fakes):
    sms("SM1", "STOP")
    sms("SM2", "Start")
    drain(worker)
    assert db.execute("select count(*) as n from opt_outs").fetchone()["n"] == 0


def test_real_reply_hands_over_to_a_person(db, worker, fakes):
    post_lead("acme", LEAD)
    drain(worker)
    sms("SM1", "Can you come Tuesday morning?")
    drain(worker)

    assert db.execute("select human_owner from leads").fetchone()["human_owner"] is True
    assert _followup(db)["status"] == "cancelled"
    assert fakes.contacts()["acme:L1"]["stage"] == "replied"
    alert = [a["text"] for a in fakes.log("alerts")][0]
    assert "Tuesday" in alert and "+15557654321" not in alert  # number is masked
