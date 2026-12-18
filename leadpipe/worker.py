"""Worker process.

    python -m leadpipe.worker

Each pass: beat, reap expired leases, then for each client with due work try to
take that client's advisory lock and drain a batch of its jobs. The lock lives on
a dedicated connection, so if this process is killed Postgres releases it as soon
as the socket closes, and the client's jobs come back once their leases expire.

SIGTERM/SIGINT finish the current job and exit cleanly (systemd and docker stop
both send SIGTERM first).
"""

import os
import signal
import socket
import threading
import time
import traceback
import uuid
from pathlib import Path

from . import handlers, ledger
from .adapters.http import Permanent, ProviderError, RateLimited
from .config import settings
from .db import connect, tx
from .effects import Ambiguous

LOCK_NS = 7301  # advisory lock namespace for "one worker per client"
BATCH = int(os.environ.get("WORKER_BATCH", "20"))
POLL_S = float(os.environ.get("WORKER_POLL_S", "1.0"))
HEARTBEAT_FILE = Path(os.environ.get("HEARTBEAT_FILE", "/tmp/leadpipe-worker.beat"))


class Worker:
    def __init__(self, worker_id: str | None = None):
        self.id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.stopping = threading.Event()
        self.current: dict | None = None
        self.lock_conn = connect(autocommit=True)
        self.started = time.time()

    def stop(self, *_):
        print(f"[{self.id}] stopping after current job", flush=True)
        self.stopping.set()

    # heartbeat runs on its own thread so a slow provider call doesn't let the
    # lease run out underneath us
    def _beat_loop(self):
        with connect(autocommit=True) as conn:
            while not self.stopping.is_set():
                self.beat(conn)
                self.stopping.wait(settings.lease_seconds / 3)

    def beat(self, conn):
        job = self.current
        conn.execute(
            """
            insert into heartbeats (worker_id, host, pid, started_at, beat_at, current_job)
            values (%s, %s, %s, to_timestamp(%s), now(), %s)
            on conflict (worker_id) do update set beat_at = now(),
                current_job = excluded.current_job
            """,
            (self.id, socket.gethostname(), os.getpid(), self.started, job and job["id"]),
        )
        if job:
            ledger.extend(conn, job["id"], self.id, settings.lease_seconds)
        HEARTBEAT_FILE.touch()

    def due_clients(self) -> list[str]:
        with tx() as conn:
            rows = conn.execute(
                """
                select j.client_slug from jobs j join clients c on c.slug = j.client_slug
                where j.status = 'queued' and j.run_after <= now() and not c.paused
                group by j.client_slug order by min(j.run_after) limit 50
                """
            ).fetchall()
        return [r["client_slug"] for r in rows]

    def try_lock(self, client: str) -> bool:
        return self.lock_conn.execute(
            "select pg_try_advisory_lock(%s, hashtext(%s)) as ok", (LOCK_NS, client)
        ).fetchone()["ok"]

    def unlock(self, client: str) -> None:
        self.lock_conn.execute("select pg_advisory_unlock(%s, hashtext(%s))", (LOCK_NS, client))

    def run_job(self, job: dict) -> str:
        fn = handlers.HANDLERS.get(job["kind"])
        self.current = job
        try:
            if fn is None:
                raise Permanent(f"no handler for {job['kind']}")
            fn(job)
            return "done"
        except handlers.Skip as e:
            with tx() as conn:
                ledger.complete(conn, job, {"skipped": str(e)})
            return "skipped"
        except handlers.Defer as e:
            with tx() as conn:
                ledger.defer(conn, job, e.seconds, str(e))
            return "deferred"
        except RateLimited as e:
            with tx() as conn:
                ledger.defer(conn, job, e.retry_after, str(e))
            return "rate_limited"
        except Ambiguous as e:
            with tx() as conn:
                ledger.hold(conn, job, str(e))
                ledger.enqueue(conn, job["client_slug"], "alert.send", f"alert:held:{job['id']}",
                               {"text": f"Job {job['id']} ({job['kind']}) held: {e}"})
            return "held"
        except Exception as e:  # noqa: BLE001 - anything else is a failed attempt
            permanent = isinstance(e, Permanent | LookupError | KeyError)
            msg = f"{type(e).__name__}: {e}"
            if not isinstance(e, ProviderError):
                msg += "\n" + traceback.format_exc(limit=5)
            with tx() as conn:
                outcome = ledger.fail(conn, job, msg, permanent=permanent)
            if outcome == "dead":
                text = f"Job {job['id']} ({job['kind']}) is dead: {msg[:300]}"
                with tx() as conn:
                    ledger.enqueue(conn, job["client_slug"], "alert.send",
                                   f"alert:dead:{job['id']}", {"text": text})
            return outcome
        finally:
            self.current = None

    def drain(self, client: str) -> int:
        n = 0
        while n < BATCH and not self.stopping.is_set():
            with tx() as conn:
                job = ledger.claim(conn, client, self.id, settings.lease_seconds)
            if job is None:
                break
            outcome = self.run_job(job)
            print(f"[{self.id}] {client} job {job['id']} {job['kind']} -> {outcome}", flush=True)
            n += 1
        return n

    def tick(self) -> int:
        with tx() as conn:
            reaped = ledger.reap(conn)
        if reaped:
            print(f"[{self.id}] requeued {reaped} job(s) with expired leases", flush=True)
        done = 0
        for client in self.due_clients():
            if self.stopping.is_set():
                break
            if not self.try_lock(client):
                continue  # someone else has this client
            try:
                done += self.drain(client)
            finally:
                self.unlock(client)
        return done

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        threading.Thread(target=self._beat_loop, daemon=True).start()
        print(f"[{self.id}] up", flush=True)
        while not self.stopping.is_set():
            try:
                if self.tick() == 0:
                    self.stopping.wait(POLL_S)
            except Exception:  # noqa: BLE001
                # db blip etc. Don't die, but don't spin either.
                traceback.print_exc()
                if self.lock_conn.closed or self.lock_conn.broken:
                    try:
                        self.lock_conn = connect(autocommit=True)
                    except Exception:  # noqa: BLE001
                        pass
                self.stopping.wait(5)
        with connect(autocommit=True) as conn:
            conn.execute("delete from heartbeats where worker_id = %s", (self.id,))
        self.lock_conn.close()
        print(f"[{self.id}] bye", flush=True)


if __name__ == "__main__":
    Worker().run()
