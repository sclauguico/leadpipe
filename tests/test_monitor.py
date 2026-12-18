from leadpipe import monitor


def test_alerts_once_then_resolves(db, fakes):
    db.execute("insert into heartbeats values "
               "('w1', 'h', 1, now(), now() - interval '5 min', null)")
    monitor.run_once()
    monitor.run_once()
    texts = [a["text"] for a in fakes.log("alerts")]
    assert len(texts) == 1 and "w1 last beat" in texts[0]

    db.execute("update heartbeats set beat_at = now()")
    monitor.run_once()
    assert fakes.log("alerts")[-1]["text"].startswith("[leadpipe] resolved")


def test_no_workers_and_dead_jobs(db, fakes):
    db.execute("insert into jobs (client_slug, kind, idem_key, status) "
               "values ('acme', 'x', 'k', 'dead')")
    problems = monitor.run_once()
    assert set(problems) == {"no-workers", "jobs-dead"}
