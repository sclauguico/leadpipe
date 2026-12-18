"""Health checks that page someone.

    python -m leadpipe.monitor          # loop every 30s
    python -m leadpipe.monitor --once   # for a systemd timer / cron

Posts straight to the alert webhook rather than going through the job queue,
since the queue being stuck is one of the things it's checking for.
"""

import sys
import time

from .adapters import alerts
from .db import tx

STALE_WORKER_S = 90
BACKLOG_S = 300
REPEAT_S = 3600
FORGET_WORKER_S = 600


def checks(conn) -> dict[str, str]:
    """Current problems, keyed so the same problem doesn't re-alert every pass."""
    problems = {}
    workers = conn.execute(
        "select worker_id, extract(epoch from now() - beat_at)::int as age from heartbeats"
    ).fetchall()
    if not workers:
        problems["no-workers"] = "No worker heartbeats at all. Is the worker service running?"
    for w in workers:
        if w["age"] > STALE_WORKER_S:
            problems[f"stale:{w['worker_id']}"] = (
                f"Worker {w['worker_id']} last beat {w['age']}s ago")
    oldest = conn.execute(
        "select extract(epoch from now() - min(run_after))::int as s from jobs "
        "where status = 'queued' and run_after <= now()"
    ).fetchone()["s"]
    if oldest and oldest > BACKLOG_S:
        problems["backlog"] = f"Oldest due job has waited {oldest}s"
    stuck = conn.execute(
        "select status::text, count(*) as n from jobs where status in ('dead', 'held') "
        "group by 1"
    ).fetchall()
    for r in stuck:
        problems[f"jobs-{r['status']}"] = f"{r['n']} job(s) {r['status']}, need a look"
    return problems


def run_once() -> dict[str, str]:
    with tx() as conn:
        # A killed worker never deletes its own row, and the restarted process gets a
        # new id. Alert on it for a while, then drop it quietly: by then it's either
        # back under a new id or the "no workers" check is firing.
        gone = conn.execute(
            "delete from heartbeats where beat_at < now() - make_interval(secs => %s) "
            "returning worker_id", (FORGET_WORKER_S,)).fetchall()
        for g in gone:
            conn.execute("update alerts set resolved_at = now() where key = %s "
                         "and resolved_at is null", (f"stale:{g['worker_id']}",))
        problems = checks(conn)
        open_ = {r["key"]: r for r in conn.execute(
            "select * from alerts where resolved_at is null").fetchall()}
        to_send = []
        for key, msg in problems.items():
            row = open_.get(key)
            if row is None:
                conn.execute(
                    "insert into alerts (key, message) values (%s, %s) on conflict (key) do "
                    "update set message = excluded.message, first_at = now(), last_sent = now(), "
                    "resolved_at = null", (key, msg))
                to_send.append(msg)
            elif time.time() - row["last_sent"].timestamp() > REPEAT_S:
                conn.execute("update alerts set last_sent = now(), message = %s where key = %s",
                             (msg, key))
                to_send.append(f"still happening: {msg}")
        for key, row in open_.items():
            if key not in problems:
                conn.execute("update alerts set resolved_at = now() where key = %s", (key,))
                to_send.append(f"resolved: {row['message']}")
    for msg in to_send:
        try:
            alerts.post(f"[leadpipe] {msg}")
        except Exception as e:  # noqa: BLE001
            print(f"alert post failed: {e}", flush=True)
    return problems


if __name__ == "__main__":
    if "--once" in sys.argv:
        run_once()
    else:
        while True:
            run_once()
            time.sleep(30)
