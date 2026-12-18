import psycopg
from psycopg.rows import dict_row

from leadpipe import ledger

from .conftest import BASE_URL


def conn():
    return psycopg.connect(BASE_URL, autocommit=True, row_factory=dict_row)


def test_enqueue_is_idempotent(db):
    assert ledger.enqueue(db, "acme", "x", "k1") is not None
    assert ledger.enqueue(db, "acme", "x", "k1") is None


def test_two_claimers_never_get_the_same_job(db):
    for i in range(5):
        ledger.enqueue(db, "acme", "x", f"k{i}")
    a, b = conn(), conn()
    got = []
    with a.transaction(), b.transaction():
        # both transactions open at once; SKIP LOCKED hands them different rows
        ja = ledger.claim(a, "acme", "A", 60)
        jb = ledger.claim(b, "acme", "B", 60)
        got = [ja["id"], jb["id"]]
    assert got[0] != got[1]


def test_lost_lease_cannot_complete(db):
    ledger.enqueue(db, "acme", "x", "k")
    job = ledger.claim(db, "acme", "A", 60)
    db.execute("update jobs set lease_until = now() - interval '1 second'")
    assert ledger.reap(db) == 1
    again = ledger.claim(db, "acme", "B", 60)
    assert again["id"] == job["id"] and again["attempts"] == 2
    # the original worker comes back from the dead and tries to finish
    assert not ledger.complete(db, job)
    assert ledger.complete(db, again)


def test_fail_retries_then_dies(db):
    ledger.enqueue(db, "acme", "x", "k")
    db.execute("update jobs set max_attempts = 2")
    job = ledger.claim(db, "acme", "A", 60)
    assert ledger.fail(db, job, "boom") == "retry"
    db.execute("update jobs set run_after = now()")
    job = ledger.claim(db, "acme", "A", 60)
    assert ledger.fail(db, job, "boom") == "dead"
    assert db.execute("select status::text from jobs").fetchone()["status"] == "dead"


def test_defer_does_not_spend_an_attempt(db):
    ledger.enqueue(db, "acme", "x", "k")
    job = ledger.claim(db, "acme", "A", 60)
    assert ledger.defer(db, job, 30, "429")
    row = db.execute("select attempts, run_after > now() + interval '25s' as later "
                     "from jobs").fetchone()
    assert row == {"attempts": 0, "later": True}


def test_backoff_is_capped():
    assert all(0 <= ledger.backoff(n, cap=60) <= 60 for n in range(1, 30))
