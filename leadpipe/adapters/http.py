"""Shared HTTP plumbing for the provider adapters.

Adapters don't retry on their own. They raise one of the errors below and the
worker decides: RateLimited -> defer by Retry-After, Transient -> backoff,
Permanent -> dead letter.
"""

import email.utils
import time

import httpx


class ProviderError(Exception):
    # False when we know the request was rejected (we got a status code back, or
    # never connected). True when it may have gone through: timeouts mid-request.
    maybe_sent = False


class Transient(ProviderError):
    pass


class Permanent(ProviderError):
    pass


class RateLimited(ProviderError):
    def __init__(self, retry_after: float, msg: str = "429"):
        super().__init__(f"{msg} (retry after {retry_after:.0f}s)")
        self.retry_after = retry_after


def parse_retry_after(value: str | None, default: float = 30, now: float | None = None) -> float:
    """Retry-After is either delta-seconds or an HTTP date."""
    if not value:
        return default
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return default
    return max(0.0, when - (now or time.time()))


def raise_for(resp: httpx.Response, provider: str) -> None:
    if resp.status_code < 400:
        return
    detail = f"{provider} {resp.status_code}: {resp.text[:300]}"
    if resp.status_code == 429:
        raise RateLimited(parse_retry_after(resp.headers.get("retry-after")), detail)
    # 408/409 can come back from a provider mid-incident; treat as retryable
    if resp.status_code >= 500 or resp.status_code in (408, 409):
        raise Transient(detail)
    raise Permanent(detail)


_client: httpx.Client | None = None


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))
    return _client


def request(method: str, url: str, provider: str, **kw) -> httpx.Response:
    try:
        resp = client().request(method, url, **kw)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise Transient(f"{provider} connect: {e}") from e
    except (httpx.TimeoutException, httpx.TransportError) as e:
        # we don't know if it landed
        err = Transient(f"{provider} {type(e).__name__}: {e}")
        err.maybe_sent = True
        raise err from e
    raise_for(resp, provider)
    return resp
