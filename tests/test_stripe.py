from .conftest import drain
from .helpers import post_lead, post_stripe, stripe_event


def payment(db):
    return db.execute("select * from payments").fetchone()


def pi(amount=10000):
    return {"id": "pi_1", "amount": amount, "amount_received": amount,
            "metadata": {"lead_id": "L1"}}


def charge(**kw):
    return {"id": "ch_1", "payment_intent": "pi_1", "amount": 10000, **kw}


def test_paid_then_refunded(db, worker, fakes):
    post_lead("acme", {"id": "L1", "name": "Dana", "email": "d@example.com"})
    post_stripe(stripe_event("evt_1", "payment_intent.succeeded", pi(), 1000))
    drain(worker)
    assert payment(db)["status"] == "paid"
    assert fakes.contacts()["acme:L1"]["stage"] == "won"

    post_stripe(stripe_event("evt_2", "charge.refunded", charge(amount_refunded=2500), 2000))
    drain(worker)
    assert (payment(db)["status"], payment(db)["refunded_cents"]) == ("partially_refunded", 2500)

    post_stripe(stripe_event("evt_3", "charge.refunded", charge(amount_refunded=10000), 3000))
    drain(worker)
    assert (payment(db)["status"], payment(db)["refunded_cents"]) == ("refunded", 10000)
    assert fakes.contacts()["acme:L1"]["stage"] == "refunded"


def test_late_success_does_not_undo_refund(db, worker, fakes):
    # Stripe delivered these out of order
    post_stripe(stripe_event("evt_2", "charge.refunded", charge(amount_refunded=10000), 2000))
    post_stripe(stripe_event("evt_1", "payment_intent.succeeded", pi(), 1000))
    drain(worker)
    assert payment(db)["status"] == "refunded"


def test_dispute_alerts_and_resolves(db, worker, fakes):
    post_stripe(stripe_event("evt_1", "payment_intent.succeeded", pi(), 1000))
    post_stripe(stripe_event("evt_2", "charge.dispute.created",
                             charge(reason="fraudulent"), 2000))
    drain(worker)
    assert payment(db)["status"] == "disputed"
    assert "fraudulent" in fakes.log("alerts")[0]["text"]

    post_stripe(stripe_event("evt_3", "charge.dispute.closed", charge(status="won"), 3000))
    drain(worker)
    assert payment(db)["status"] == "dispute_won"


def test_subscription_cancel_and_uncancel(db, worker, fakes):
    sub = {"id": "sub_1", "metadata": {"lead_id": "L9"}}
    post_stripe(stripe_event("evt_1", "customer.subscription.updated",
                             {**sub, "cancel_at_period_end": True}, 1000))
    drain(worker)
    assert payment(db)["status"] == "cancelling"
    post_stripe(stripe_event("evt_2", "customer.subscription.updated",
                             {**sub, "cancel_at_period_end": False}, 2000))
    drain(worker)
    assert payment(db)["status"] == "active"
    post_stripe(stripe_event("evt_3", "customer.subscription.deleted", dict(sub), 3000))
    drain(worker)
    assert payment(db)["status"] == "cancelled"
    assert fakes.contacts()["acme:L9"]["stage"] == "churned"


def test_unknown_event_types_are_ignored(db, worker, fakes):
    post_stripe(stripe_event("evt_1", "invoice.finalized", {"id": "in_1"}, 1000))
    drain(worker)
    assert payment(db) is None
