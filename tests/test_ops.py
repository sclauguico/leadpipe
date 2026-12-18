from .conftest import job_rows
from .helpers import client, post_lead

AUTH = ("admin", "admin")


def test_ops_needs_auth(db):
    assert client.get("/ops").status_code == 401
    assert client.get("/ops", auth=("admin", "wrong")).status_code == 401


def test_ops_page_renders_and_escapes(db):
    evil = "<img src=x onerror=alert(1)>"
    post_lead("acme", {"id": evil, "name": "x", "email": "x@example.com"})
    assert "lead.received" in client.get("/ops", auth=AUTH).text
    r = client.get("/ops?tab=webhooks", auth=AUTH)
    assert r.status_code == 200
    assert evil not in r.text and "&lt;img src=x" in r.text


def test_ops_replay_dead_job(db):
    db.execute("insert into jobs (client_slug, kind, idem_key, status) "
               "values ('acme', 'x', 'k', 'dead')")
    jid = job_rows(db)[0]["id"]
    r = client.post(f"/ops/jobs/{jid}/replay", auth=AUTH, follow_redirects=False)
    assert r.status_code == 303 and "requeued" in r.headers["location"]
    assert job_rows(db)[0]["status"] == "queued"
