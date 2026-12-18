import pytest

from leadpipe import signing

BODY = b'{"id": "1"}'


def test_lead_signature_roundtrip():
    sig = signing.sign_lead("s3cret", BODY, 1_700_000_000)
    signing.verify_lead("s3cret", BODY, "1700000000", sig, now=1_700_000_010)


@pytest.mark.parametrize("secret,body,ts,now", [
    ("wrong", BODY, "1700000000", 1_700_000_000),        # wrong secret
    ("s3cret", b'{"id": "2"}', "1700000000", 1_700_000_000),  # body changed
    ("s3cret", BODY, "1700000000", 1_700_000_301),        # too old (replay)
    ("s3cret", BODY, "not-a-number", 1_700_000_000),
])
def test_lead_signature_rejects(secret, body, ts, now):
    sig = signing.sign_lead("s3cret", BODY, 1_700_000_000)
    with pytest.raises(signing.BadSignature):
        signing.verify_lead(secret, body, ts, sig, now=now)


def test_stripe_accepts_any_v1_during_rotation():
    good = signing.sign_stripe("new", BODY, 1_700_000_000).split("v1=")[1]
    header = f"t=1700000000,v1=deadbeef,v1={good}"
    signing.verify_stripe("new", BODY, header, now=1_700_000_000)


def test_stripe_rejects_malformed_and_tampered():
    with pytest.raises(signing.BadSignature):
        signing.verify_stripe("k", BODY, "garbage", now=1_700_000_000)
    header = signing.sign_stripe("k", BODY, 1_700_000_000)
    with pytest.raises(signing.BadSignature):
        signing.verify_stripe("k", BODY + b" ", header, now=1_700_000_000)


def test_twilio_signature_depends_on_url_and_params():
    params = {"From": "+15551234567", "Body": "STOP", "MessageSid": "SM1"}
    url = "https://hooks.example.test/hooks/twilio/sms"
    sig = signing.sign_twilio("tok", url, params)
    signing.verify_twilio("tok", url, params, sig)
    with pytest.raises(signing.BadSignature):
        signing.verify_twilio("tok", url + "?x=1", params, sig)
    with pytest.raises(signing.BadSignature):
        signing.verify_twilio("tok", url, {**params, "Body": "START"}, sig)
