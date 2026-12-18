from leadpipe import ledger
from leadpipe.worker import Worker


def test_one_worker_per_client(db, fakes):
    for i in range(3):
        ledger.enqueue(db, "acme", "alert.send", f"a{i}", {"text": "hi"})
        ledger.enqueue(db, "birch", "alert.send", f"b{i}", {"text": "hi"})
    w1, w2 = Worker("w1"), Worker("w2")
    try:
        assert w1.try_lock("acme")
        assert not w2.try_lock("acme")
        # w2 skips acme and still gets birch done
        w2.tick()
        left = db.execute("select client_slug, count(*) as n from jobs "
                          "where status = 'queued' group by 1").fetchall()
        assert left == [{"client_slug": "acme", "n": 3}]
        w1.unlock("acme")
        assert w2.try_lock("acme")
    finally:
        w1.lock_conn.close()
        w2.lock_conn.close()


def test_lock_released_when_worker_connection_dies(db, fakes):
    w1, w2 = Worker("w1"), Worker("w2")
    try:
        assert w1.try_lock("acme")
        w1.lock_conn.close()  # what a SIGKILL looks like from Postgres' side
        assert w2.try_lock("acme")
    finally:
        w2.lock_conn.close()
