import os
import socket
import threading
import time

import httpx
import psycopg
import pytest
import uvicorn


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


FAKES_PORT = _free_port()
FAKES = f"http://127.0.0.1:{FAKES_PORT}"
BASE_URL = os.environ.get("TEST_DATABASE_URL",
                          "postgresql://leadpipe:leadpipe@localhost:5434/leadpipe_test")

# Settings are read at import time, so this has to happen before leadpipe is imported.
os.environ.update({
    "DATABASE_URL": BASE_URL,
    "STRIPE_WEBHOOK_SECRET": "whsec_test",
    "TWILIO_AUTH_TOKEN": "twilio_test",
    "PUBLIC_BASE_URL": "https://hooks.example.test",
    "RESEND_API_URL": f"{FAKES}/resend",
    "RESEND_API_KEY": "re_test",
    "TWILIO_API_URL": f"{FAKES}/twilio",
    "TWILIO_ACCOUNT_SID": "ACtest",
    "TWILIO_FROM": "+15550001111",
    "CRM_API_URL": f"{FAKES}/crm",
    "ALERT_WEBHOOK_URL": f"{FAKES}/alerts",
    "ADMIN_TOKEN": "admin",
    "FOLLOWUP_DELAY_S": "3600",
    "HEARTBEAT_FILE": "/tmp/leadpipe-test.beat",
})

from leadpipe.migrate import migrate  # noqa: E402

TABLES = "effects, jobs, inbound_events, opt_outs, payments, leads, heartbeats, alerts, clients"


def _ensure_db():
    *rest, name = BASE_URL.rsplit("/", 1)
    admin = rest[0] + "/postgres"
    with psycopg.connect(admin, autocommit=True) as conn:
        if not conn.execute("select 1 from pg_database where datname = %s", (name,)).fetchone():
            conn.execute(f'create database "{name}"')


@pytest.fixture(scope="session", autouse=True)
def database():
    _ensure_db()
    migrate(BASE_URL)


@pytest.fixture(scope="session", autouse=True)
def fakes_server():
    from fakes.providers import app

    server = uvicorn.Server(uvicorn.Config(app, port=FAKES_PORT, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield
    server.should_exit = True


class Fakes:
    def log(self, provider=None):
        return httpx.get(f"{FAKES}/_log", params={"provider": provider} if provider else {}).json()

    def faults(self, **f):
        httpx.post(f"{FAKES}/_faults", json=f)

    def contacts(self):
        return httpx.get(f"{FAKES}/_contacts").json()


@pytest.fixture
def fakes():
    httpx.post(f"{FAKES}/_reset")
    return Fakes()


@pytest.fixture
def db(database):
    with psycopg.connect(BASE_URL, autocommit=True,
                         row_factory=psycopg.rows.dict_row) as conn:
        conn.execute(f"truncate {TABLES} cascade")
        conn.execute(
            "insert into clients (slug, name, webhook_secret, from_email, sms_number) values "
            "('acme', 'Acme Roofing', 'acme-secret', 'hello@acme.test', '+15550001111'), "
            "('birch', 'Birch Dental', 'birch-secret', 'hi@birch.test', '+15550002222')"
        )
        yield conn


@pytest.fixture
def worker(db, fakes, monkeypatch):
    from leadpipe import handlers
    from leadpipe.worker import Worker

    # otherwise SMS tests fail if you run them at night in New York
    monkeypatch.setattr(handlers, "_quiet_hours_wait", lambda tz: 0)

    w = Worker("test-worker")
    yield w
    w.lock_conn.close()


def drain(w, rounds: int = 20) -> None:
    """Run worker passes until nothing is due."""
    for _ in range(rounds):
        if w.tick() == 0:
            return
    raise AssertionError("queue never drained")


def job_rows(db, **where):
    sql = "select * from jobs"
    if where:
        sql += " where " + " and ".join(f"{k} = %({k})s" for k in where)
    return db.execute(sql + " order by id", where).fetchall()
