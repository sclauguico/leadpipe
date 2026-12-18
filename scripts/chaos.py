"""Crash test: send a pile of leads (with duplicates) while SIGKILLing workers.

    uv run python scripts/chaos.py --leads 300 --workers 3 --kills 20

Starts its own API, fake providers and workers against a scratch database, flaky
providers included. At the end every lead should have exactly one welcome email
and one CRM contact. SMS is at-most-once: a text whose send was interrupted gets
held for a person rather than sent twice, so texts + held must add up.
"""

import argparse
import json
import os
import random
import signal
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from leadpipe import signing  # noqa: E402

ADMIN = os.environ.get("CHAOS_ADMIN_DB", "postgresql://leadpipe:leadpipe@localhost:5434/postgres")
DB = ADMIN.rsplit("/", 1)[0] + "/leadpipe_chaos"
API, FAKES = "http://127.0.0.1:8110", "http://127.0.0.1:8111"

ENV = {
    **os.environ,
    "DATABASE_URL": DB,
    "RESEND_API_URL": f"{FAKES}/resend",
    "RESEND_API_KEY": "x",
    "TWILIO_API_URL": f"{FAKES}/twilio",
    "TWILIO_ACCOUNT_SID": "ACx",
    "TWILIO_AUTH_TOKEN": "x",
    "TWILIO_FROM": "+15550001111",
    "CRM_API_URL": f"{FAKES}/crm",
    "ALERT_WEBHOOK_URL": f"{FAKES}/alerts",
    "LEASE_SECONDS": "6",
    "WORKER_POLL_S": "0.2",
    "WORKER_BATCH": "5",
    "FOLLOWUP_DELAY_S": "86400",
    "PYTHONUNBUFFERED": "1",
}
PY = sys.executable
CLIENTS = ["acme", "birch", "cedar", "dune"]


def _daytime_tz() -> str:
    # pick a fixed-offset zone where it's around noon right now, so the texts aren't
    # deferred by quiet hours whenever this runs (Etc/GMT signs are inverted)
    offset = 12 - time.gmtime().tm_hour
    offset = max(-12, min(14, offset if offset <= 14 else offset - 24))
    return "Etc/GMT" + (f"{-offset:+d}" if offset else "")


DAYTIME_TZ = _daytime_tz()


def sh(*args, **kw):
    return subprocess.Popen(args, cwd=ROOT, env=ENV, stdout=kw.pop("out", subprocess.DEVNULL),
                            stderr=subprocess.STDOUT, **kw)


def wait_http(url):
    for _ in range(100):
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise SystemExit(f"{url} never came up")


def reset_db():
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute("drop database if exists leadpipe_chaos with (force)")
        c.execute("create database leadpipe_chaos")
    subprocess.run([PY, "-m", "leadpipe.migrate"], cwd=ROOT, env=ENV, check=True,
                   stdout=subprocess.DEVNULL)
    with psycopg.connect(DB, autocommit=True) as c:
        for i, slug in enumerate(CLIENTS):
            c.execute("insert into clients (slug, name, webhook_secret, from_email, sms_number) "
                      "values (%s, %s, %s, %s, %s)",
                      (slug, slug.title(), f"{slug}-secret", f"hi@{slug}.test", f"+1555000{i:04}"))


def send_lead(i: int) -> None:
    slug = CLIENTS[i % len(CLIENTS)]
    lead = {"id": f"L{i}", "name": f"Lead {i}", "email": f"lead{i}@example.com",
            "phone": f"+1555{i:07}", "tz": DAYTIME_TZ}
    body = json.dumps(lead).encode()
    # each lead is delivered 1-3 times, like a form plugin retrying
    for _ in range(random.randint(1, 3)):
        ts = int(time.time())
        for _try in range(5):
            try:
                httpx.post(f"{API}/hooks/leads/{slug}", content=body, timeout=10, headers={
                    "x-leadpipe-timestamp": str(ts),
                    "x-leadpipe-signature": signing.sign_lead(f"{slug}-secret", body, ts)})
                break
            except httpx.HTTPError:
                time.sleep(0.2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--leads", type=int, default=300)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--kills", type=int, default=20)
    ap.add_argument("--timeout", type=int, default=240)
    args = ap.parse_args()
    random.seed(7)

    reset_db()
    procs = [
        sh(PY, "-m", "uvicorn", "fakes.providers:app", "--port", "8111", "--log-level", "warning"),
        sh(PY, "-m", "uvicorn", "leadpipe.api:app", "--port", "8110", "--log-level", "warning"),
    ]
    workers = []
    log = open(ROOT / "chaos-workers.log", "w")
    try:
        wait_http(f"{FAKES}/_log")
        wait_http(f"{API}/healthz")
        httpx.post(f"{FAKES}/_faults", json={
            "resend": {"rate_limit_every": 13, "retry_after": 1, "error_rate": 0.05,
                       "hang_rate": 0.01},
            "twilio": {"error_rate": 0.05, "hang_rate": 0.01},
            "crm": {"rate_limit_every": 17, "retry_after": 1, "error_rate": 0.05},
        })
        workers = [sh(PY, "-m", "leadpipe.worker", out=log) for _ in range(args.workers)]

        with ThreadPoolExecutor(16) as pool:
            sending = pool.map(send_lead, range(args.leads))
            kills = 0
            started = time.time()
            print(f"sending {args.leads} leads (each 1-3 times) to {args.workers} workers, "
                  f"providers set to fail sometimes", flush=True)
            while kills < args.kills:
                time.sleep(random.uniform(0.3, 1.2))
                victim = random.randrange(len(workers))
                pid = workers[victim].pid
                workers[victim].send_signal(signal.SIGKILL)
                workers[victim].wait()
                workers[victim] = sh(PY, "-m", "leadpipe.worker", out=log)
                kills += 1
                try:
                    emails = sum(1 for e in httpx.get(f"{FAKES}/_log", timeout=2).json()
                                 if e["provider"] == "resend")
                except httpx.HTTPError:
                    emails = "?"
                print(f"  {time.time() - started:5.1f}s  kill -9 worker {pid}, restarted"
                      f"   (emails sent so far: {emails})", flush=True)
            list(sending)
        print(f"sent {args.leads} leads, killed {kills} workers in {time.time() - started:.0f}s")

        deadline = time.time() + args.timeout
        with psycopg.connect(DB, autocommit=True, row_factory=dict_row) as c:
            while time.time() < deadline:
                left = c.execute(
                    "select count(*) as n from jobs where status in ('queued', 'running') "
                    "and run_after < now() + interval '1 hour'").fetchone()["n"]
                if left == 0:
                    break
                time.sleep(1)
            else:
                raise SystemExit(f"FAIL: {left} jobs still pending after {args.timeout}s")
            stats = {r["status"]: r["n"] for r in c.execute(
                "select status::text, count(*) as n from jobs group by 1").fetchall()}
            held_phones = [r["phone"] for r in c.execute(
                "select l.phone from jobs j join leads l on l.client_slug = j.client_slug "
                "and l.id = j.payload->>'lead_id' where j.status = 'held' and j.kind = 'sms.send'"
            ).fetchall()]
            held = len(held_phones)
            dead = c.execute("select kind, last_error from jobs where status = 'dead'").fetchall()
            inbound = c.execute("select count(*) as n from inbound_events").fetchone()["n"]
            retried = c.execute("select count(*) as n from jobs where attempts > 1").fetchone()["n"]
        sent = httpx.get(f"{FAKES}/_log").json()
        contacts = httpx.get(f"{FAKES}/_contacts").json()
    finally:
        for p in workers + procs:
            p.terminate()
        for p in workers + procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        log.close()

    emails = Counter(e["to"] for e in sent if e["provider"] == "resend")
    texts = Counter(e["to"] for e in sent if e["provider"] == "twilio")
    n = args.leads
    print(f"webhooks stored: {inbound} (from {n} leads, duplicates dropped)")
    print(f"jobs: {stats} (queued = tomorrow's follow-up texts)")
    print(f"jobs that needed more than one attempt: {retried}")
    print(f"emails: {sum(emails.values())} to {len(emails)} leads, "
          f"max per lead {max(emails.values(), default=0)}")
    print(f"crm contacts: {len(contacts)}")
    print(f"texts: {sum(texts.values())} to {len(texts)} leads, "
          f"max per lead {max(texts.values(), default=0)}")
    if held:
        went_out = sum(1 for p in held_phones if texts.get(p))
        print(f"texts held for a person: {held} ({went_out} had actually gone out, "
              f"so an automatic resend would have double-texted)")

    problems = []
    if inbound != n:
        problems.append(f"expected {n} stored webhooks, got {inbound}")
    if len(emails) != n or max(emails.values()) != 1:
        problems.append("every lead should get exactly one email")
    if len(contacts) != n:
        problems.append(f"expected {n} crm contacts, got {len(contacts)}")
    if texts and max(texts.values()) > 1:
        problems.append("someone got the same text twice")
    if len(texts) + held < n:
        problems.append(f"{n - len(texts) - held} texts neither sent nor held")
    for d in dead:
        problems.append(f"dead job {d['kind']}: {d['last_error'][:120]}")
    if problems:
        print("FAIL\n  " + "\n  ".join(problems))
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
