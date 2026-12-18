import email.utils

import httpx
import pytest

from leadpipe.adapters.http import Permanent, RateLimited, Transient, parse_retry_after, raise_for


def test_retry_after_seconds_and_date():
    assert parse_retry_after("12") == 12
    when = email.utils.formatdate(1_700_000_090, usegmt=True)
    assert parse_retry_after(when, now=1_700_000_000) == pytest.approx(90)
    assert parse_retry_after(None) == 30
    assert parse_retry_after("soon") == 30


@pytest.mark.parametrize("status,exc", [
    (429, RateLimited), (500, Transient), (503, Transient), (408, Transient),
    (400, Permanent), (401, Permanent), (422, Permanent),
])
def test_status_mapping(status, exc):
    resp = httpx.Response(status, headers={"retry-after": "7"}, text="nope")
    with pytest.raises(exc) as e:
        raise_for(resp, "x")
    if exc is RateLimited:
        assert e.value.retry_after == 7
    assert not e.value.maybe_sent
