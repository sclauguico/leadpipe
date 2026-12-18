"""The job ledger.

A job is claimed by flipping it to `running` with a lease. If the worker dies the
lease runs out and `reap()` puts the job back. Completing or failing a job is
fenced on (id, worker_id, status='running') so a worker that lost its lease can't
overwrite whatever happened after.
"""

import random

from psycopg import Connection
from psycopg.types.json import Jsonb


def enqueue(conn: Connection, client: str, kind: str, idem_key: str,
            payload: dict | None = None, delay_s: float = 0) -> int | None:
    """Returns the new job id, or None if a job with this key already exists."""
    row = conn.execute(
        """
        insert into jobs (client_slug, kind, idem_key, payload, run_after)
        values (%s, %s, %s, %s, now() + make_interval(secs => %s))
        on conflict (idem_key) do nothing
        returning id
        """,
        (client, kind, idem_key, Jsonb(payload or {}), delay_s),
    ).fetchone()
    return row["id"] if row else None


def claim(conn: Connection, client: str, worker_id: str, lease_s: int) -> dict | None:
    return conn.execute(
        """
        update jobs set status = 'running', attempts = attempts + 1, worker_id = %(w)s,
               lease_until = now() + make_interval(secs => %(lease)s), updated_at = now()
        where id = (
            select id from jobs
            where client_slug = %(c)s and status = 'queued' and run_after <= now()
            order by run_after, id
            for update skip locked
            limit 1
        )
        returning *
        """,
        {"c": client, "w": worker_id, "lease": lease_s},
    ).fetchone()


def _fenced(conn: Connection, job: dict, sql_set: str, params: dict) -> bool:
    cur = conn.execute(
        f"update jobs set {sql_set}, lease_until = null, updated_at = now() "
        "where id = %(id)s and worker_id = %(w)s and status = 'running'",
        {"id": job["id"], "w": job["worker_id"], **params},
    )
    return cur.rowcount == 1


def complete(conn: Connection, job: dict, result: dict | None = None) -> bool:
    return _fenced(conn, job, "status = 'done', result = %(r)s, last_error = null",
                   {"r": Jsonb(result or {})})


def backoff(attempt: int, base: float = 5, cap: float = 3600) -> float:
    # full jitter
    return random.uniform(0, min(cap, base * 2 ** (attempt - 1)))


def fail(conn: Connection, job: dict, error: str, permanent: bool = False) -> str:
    dead = permanent or job["attempts"] >= job["max_attempts"]
    if dead:
        _fenced(conn, job, "status = 'dead', last_error = %(e)s", {"e": error[:2000]})
        return "dead"
    _fenced(
        conn, job,
        "status = 'queued', last_error = %(e)s, run_after = now() + make_interval(secs => %(d)s)",
        {"e": error[:2000], "d": backoff(job["attempts"])},
    )
    return "retry"


def defer(conn: Connection, job: dict, seconds: float, reason: str) -> bool:
    """Push a job back without spending an attempt (rate limits, quiet hours)."""
    return _fenced(
        conn, job,
        "status = 'queued', attempts = attempts - 1, last_error = %(e)s, "
        "run_after = now() + make_interval(secs => %(d)s)",
        {"e": reason, "d": seconds},
    )


def hold(conn: Connection, job: dict, reason: str) -> bool:
    """Park a job for a person to look at. Nothing picks up `held` jobs."""
    return _fenced(conn, job, "status = 'held', last_error = %(e)s", {"e": reason})


def extend(conn: Connection, job_id: int, worker_id: str, lease_s: int) -> bool:
    cur = conn.execute(
        "update jobs set lease_until = now() + make_interval(secs => %s) "
        "where id = %s and worker_id = %s and status = 'running'",
        (lease_s, job_id, worker_id),
    )
    return cur.rowcount == 1


def reap(conn: Connection) -> int:
    """Requeue jobs whose worker stopped renewing the lease."""
    cur = conn.execute(
        """
        update jobs set
            status = case when attempts >= max_attempts then 'dead'::job_status
                          else 'queued'::job_status end,
            last_error = 'lease expired; worker ' || coalesce(worker_id, '?') || ' went away',
            lease_until = null, updated_at = now()
        where status = 'running' and lease_until < now()
        """
    )
    return cur.rowcount


def requeue(conn: Connection, job_id: int, not_sent: bool = False) -> bool:
    """Manual replay of a dead or held job.

    not_sent: someone checked the provider and the held call never went out, so
    clear the 'started' effect and let it send fresh.
    """
    if not_sent:
        conn.execute("delete from effects where job_id = %s and state = 'started'", (job_id,))
    cur = conn.execute(
        "update jobs set status = 'queued', run_after = now(), attempts = 0, "
        "updated_at = now() where id = %s and status in ('dead', 'held')",
        (job_id,),
    )
    return cur.rowcount == 1


def mark_done(conn: Connection, job_id: int, note: str) -> bool:
    """Close a held job by hand, e.g. the provider log shows the SMS did go out."""
    conn.execute("update effects set state = 'sent', sent_at = now() where job_id = %s",
                 (job_id,))
    cur = conn.execute(
        "update jobs set status = 'done', result = jsonb_build_object('manual', %s::text), "
        "updated_at = now() where id = %s and status = 'held'",
        (note, job_id),
    )
    return cur.rowcount == 1
