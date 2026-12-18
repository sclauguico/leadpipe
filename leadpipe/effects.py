"""Run an outbound call at most once per job, and record that it happened.

The sequence for a job with a side effect:

  1. tx: look up effects[job_id]. 'sent' -> already done, just finish the job.
         Otherwise write 'started' and commit.
  2. call the provider, passing the job's idem_key where the provider supports it
  3. tx: mark the effect 'sent' and complete the job together

A crash between 1 and 3 leaves 'started' behind. On the retry:
  - idempotent provider (Resend, CRM upserts): call again with the same key; the
    provider returns the original result instead of doing it twice.
  - non-idempotent provider (Twilio SMS): we can't tell whether the text went out,
    so the job is held for a person instead of risking a double text.
"""

from collections.abc import Callable

from psycopg import Connection

from . import ledger
from .adapters.http import ProviderError


class Ambiguous(Exception):
    pass


def begin(conn: Connection, job: dict, provider: str, idempotent: bool) -> dict | None:
    """Step 1. Returns the existing 'sent' effect if there is one."""
    row = conn.execute(
        "select * from effects where job_id = %s for update", (job["id"],)
    ).fetchone()
    if row is None:
        conn.execute(
            "insert into effects (job_id, provider, state) values (%s, %s, 'started')",
            (job["id"], provider),
        )
        return None
    if row["state"] == "sent":
        return row
    if not idempotent:
        raise Ambiguous(
            f"{provider} call for job {job['id']} started at {row['started_at']:%Y-%m-%d %H:%M:%S} "
            "and never confirmed; check the provider log before replaying"
        )
    return None


def finish(conn: Connection, job: dict, provider_id: str) -> bool:
    conn.execute(
        "update effects set state = 'sent', provider_id = %s, sent_at = now() where job_id = %s",
        (provider_id, job["id"]),
    )
    return ledger.complete(conn, job, {"provider_id": provider_id})


def run_once(tx, job: dict, provider: str, idempotent: bool, call: Callable[[], str]) -> str:
    """tx is a zero-arg context manager factory that yields a connection in a transaction."""
    with tx() as conn:
        done = begin(conn, job, provider, idempotent)
        if done:
            ledger.complete(conn, job, {"provider_id": done["provider_id"], "dedup": True})
            return done["provider_id"]
    try:
        provider_id = call()
    except ProviderError as e:
        if not e.maybe_sent:
            # definitely rejected, so a retry is a fresh attempt
            with tx() as conn:
                conn.execute("delete from effects where job_id = %s and state = 'started'",
                             (job["id"],))
        raise
    with tx() as conn:
        finish(conn, job, provider_id)
    return provider_id
