"""Internal ops page: /ops

Server-rendered, no JS build, behind basic auth (user "admin", password = ADMIN_TOKEN).
The test forms go through the real webhook endpoints, signatures included, so
using them exercises the same path a form plugin or Twilio would.
"""

import base64
import hmac
import json
import os
import time
import uuid
from datetime import UTC, datetime
from html import escape

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import ledger, signing
from .config import settings
from .db import tx

router = APIRouter(prefix="/ops")
SELF_URL = os.environ.get("SELF_URL", "http://127.0.0.1:8100")
FAKES_URL = os.environ.get("FAKES_URL", "")


def auth(request: Request) -> None:
    token = os.environ.get("ADMIN_TOKEN", "")
    header = request.headers.get("authorization", "")
    if token and header.startswith("Basic "):
        user, _, pw = base64.b64decode(header[6:]).decode(errors="ignore").partition(":")
        if user == "admin" and hmac.compare_digest(pw, token):
            return
    raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="leadpipe ops"'})


def ago(ts) -> str:
    if ts is None:
        return ""
    s = int((datetime.now(UTC) - ts).total_seconds())
    if s < 0:
        s = -s
        unit = f"{s}s" if s < 120 else f"{s // 60}m" if s < 7200 else f"{s // 3600}h"
        return f"in {unit}"
    return f"{s}s ago" if s < 120 else f"{s // 60}m ago" if s < 7200 else f"{s // 3600}h ago"


def e(v) -> str:
    return escape("" if v is None else str(v))


CSS = """
:root { --ink:#1d1f23; --soft:#5d636e; --rule:#e3e5e8; --bg:#fafafa; --card:#fff;
  --ok:#1a7f4b; --warn:#a15c00; --bad:#b42318; --blue:#2f5bd3; }
* { box-sizing:border-box }
body { margin:0; font:14px/1.45 ui-sans-serif,-apple-system,"Segoe UI",sans-serif;
  color:var(--ink); background:var(--bg) }
header { display:flex; gap:16px; align-items:center; flex-wrap:wrap; padding:12px 20px;
  background:var(--card); border-bottom:1px solid var(--rule); position:sticky; top:0; z-index:1 }
header b { font-size:15px } header .meta { color:var(--soft); font-size:13px }
main { padding:16px 20px 60px; max-width:1200px; margin:0 auto; display:grid; gap:16px }
.row { display:grid; gap:16px; grid-template-columns:repeat(auto-fit,minmax(340px,1fr));
  align-items:start }
.card { padding:12px 14px; border-bottom:1px solid var(--rule); display:grid; gap:6px }
.card:last-child { border-bottom:0 }
.card .top { display:flex; gap:10px; align-items:center; flex-wrap:wrap }
.card .why { color:var(--soft); font-size:13px; overflow-wrap:anywhere }
.card .actions { display:flex; gap:8px; flex-wrap:wrap }
section { background:var(--card); border:1px solid var(--rule); border-radius:6px; min-width:0 }
section h2 { font-size:13px; margin:0; padding:10px 14px; border-bottom:1px solid var(--rule);
  display:flex; justify-content:space-between; align-items:center }
section h2 small { font-weight:normal; color:var(--soft) }
.scroll { overflow-x:auto }
table { border-collapse:collapse; width:100% }
td, th { padding:7px 14px; border-bottom:1px solid var(--rule); text-align:left;
  vertical-align:top; white-space:nowrap }
th { font-weight:500; color:var(--soft); font-size:12px }
tr:last-child td { border-bottom:0 }
td.wrap { white-space:normal; min-width:220px; color:var(--soft); font-size:13px }
code, .mono { font:12px ui-monospace,Menlo,monospace }
.pill { display:inline-block; padding:1px 7px; border-radius:9px; font-size:12px;
  background:#eef0f3; color:var(--soft) }
.s-done { background:#e6f4ec; color:var(--ok) } .s-running { background:#e8eefc; color:var(--blue) }
.s-queued { background:#eef0f3 } .s-held { background:#fff1db; color:var(--warn) }
.s-dead { background:#fde8e6; color:var(--bad) } .s-cancelled { background:#eef0f3; color:#8a8f98 }
.counts { display:flex; flex-wrap:wrap; gap:8px; padding:12px 14px }
.counts div { min-width:90px } .counts b { display:block; font-size:22px; font-weight:600 }
.counts span { color:var(--soft); font-size:12px }
form.inline { display:inline } form.stack { padding:12px 14px; display:grid; gap:8px }
label { font-size:12px; color:var(--soft); display:grid; gap:3px }
input, select { font:inherit; padding:6px 8px; border:1px solid #cfd3d8; border-radius:4px;
  background:#fff; min-width:0 }
button { font:inherit; font-size:13px; padding:5px 10px; border-radius:4px; cursor:pointer;
  border:1px solid #cfd3d8; background:#fff; color:var(--ink); min-height:32px }
button.primary { background:var(--ink); color:#fff; border-color:var(--ink) }
button:hover { border-color:var(--ink) }
.empty { padding:14px; color:var(--soft) }
.flash { background:#e8eefc; border:1px solid #c7d4f7; padding:8px 12px; border-radius:6px }
.dot { width:8px; height:8px; border-radius:50%; display:inline-block; margin-right:6px;
  background:var(--ok) } .dot.stale { background:var(--bad) }
.two { display:grid; grid-template-columns:1fr 1fr; gap:8px }
@media (max-width:600px) { header, main { padding-left:12px; padding-right:12px }
  td, th { padding:7px 10px } section h2 { display:block } section h2 small { display:block }
  .row { grid-template-columns:1fr } .card .actions button { flex:1 } }
"""


def badge(status: str) -> str:
    return f'<span class="pill s-{e(status)}">{e(status)}</span>'


def table(head: list[str], rows: list[str], empty: str) -> str:
    if not rows:
        return f'<div class="empty">{e(empty)}</div>'
    th = "".join(f"<th>{h}</th>" for h in head)
    return f'<div class="scroll"><table><tr>{th}</tr>{"".join(rows)}</table></div>'


def job_actions(j: dict) -> str:
    out = []
    if j["status"] == "held":
        out.append(f'<form class="inline" method="post" action="/ops/jobs/{j["id"]}/resolve">'
                   '<button title="The provider log shows it went out">Mark sent</button></form>')
        out.append(f'<form class="inline" method="post" action="/ops/jobs/{j["id"]}/replay">'
                   '<input type="hidden" name="not_sent" value="1">'
                   '<button title="The provider log shows it did not go out">Resend</button></form>')
    if j["status"] == "dead":
        out.append(f'<form class="inline" method="post" action="/ops/jobs/{j["id"]}/replay">'
                   '<button>Replay</button></form>')
    return " ".join(out)


def outbox() -> list[dict]:
    if not FAKES_URL:
        return []
    try:
        return httpx.get(f"{FAKES_URL}/_log", timeout=2).json()[-12:][::-1]
    except httpx.HTTPError:
        return []


@router.get("", response_class=HTMLResponse, dependencies=[Depends(auth)])
def page(msg: str = "", client: str = ""):
    with tx() as conn:
        clients = conn.execute("select slug, name, sms_number from clients order by slug").fetchall()
        counts = {r["status"]: r["n"] for r in conn.execute(
            "select status::text, count(*) as n from jobs "
            "where (%(c)s = '' or client_slug = %(c)s) group by 1", {"c": client}).fetchall()}
        workers = conn.execute("select * from heartbeats order by worker_id").fetchall()
        attention = conn.execute(
            "select * from jobs where status in ('held', 'dead') "
            "and (%(c)s = '' or client_slug = %(c)s) order by updated_at desc limit 50",
            {"c": client}).fetchall()
        recent = conn.execute(
            "select * from jobs where (%(c)s = '' or client_slug = %(c)s) "
            "order by updated_at desc limit 40", {"c": client}).fetchall()
        events = conn.execute(
            "select * from inbound_events where (%(c)s = '' or client_slug = %(c)s) "
            "order by received_at desc limit 15", {"c": client}).fetchall()
        opt_outs = conn.execute(
            "select * from opt_outs where (%(c)s = '' or client_slug = %(c)s) "
            "order by created_at desc limit 20", {"c": client}).fetchall()
        payments = conn.execute(
            "select * from payments where (%(c)s = '' or client_slug = %(c)s) "
            "order by updated_at desc limit 15", {"c": client}).fetchall()
        alerts = conn.execute(
            "select * from alerts where resolved_at is null order by first_at desc").fetchall()
        oldest = conn.execute(
            "select min(run_after) as t from jobs where status = 'queued' and run_after <= now()"
        ).fetchone()["t"]

    now = datetime.now(UTC)
    live = [w for w in workers if (now - w["beat_at"]).total_seconds() < 90]

    client_opts = "".join(
        f'<option value="{e(c["slug"])}"{" selected" if c["slug"] == client else ""}>'
        f'{e(c["name"])}</option>' for c in clients)
    filt = (f'<form method="get" class="inline"><select name="client" onchange="this.form.submit()">'
            f'<option value="">All clients</option>{client_opts}</select></form>')

    order = ["queued", "running", "done", "held", "dead", "cancelled"]
    count_html = "".join(
        f'<div><b>{counts.get(s, 0)}</b><span>{badge(s)}</span></div>' for s in order)

    worker_rows = [
        f'<tr><td><span class="dot{"" if w in live else " stale"}"></span>'
        f'<span class="mono">{e(w["worker_id"])}</span></td>'
        f'<td>{e(w["current_job"] or "idle")}</td><td>{ago(w["beat_at"])}</td>'
        f'<td>{ago(w["started_at"])}</td></tr>' for w in workers]

    attention_html = "".join(
        f'<div class="card"><div class="top"><b>#{j["id"]}</b>{badge(j["status"])}'
        f'<span class="mono">{e(j["kind"])}</span><span>{e(j["client_slug"])}</span>'
        f'<span class="meta" style="color:var(--soft);font-size:12px">{ago(j["updated_at"])}</span></div>'
        f'<div class="why">{e((j["last_error"] or "")[:300])}</div>'
        f'<div class="actions">{job_actions(j)}</div></div>' for j in attention
    ) or '<div class="empty">Nothing waiting on you.</div>'

    recent_rows = [
        f'<tr><td>{j["id"]}</td><td>{e(j["client_slug"])}</td><td class="mono">{e(j["kind"])}</td>'
        f'<td>{badge(j["status"])}</td><td>{j["attempts"]}</td>'
        f'<td>{ago(j["run_after"]) if j["status"] == "queued" else ago(j["updated_at"])}</td>'
        f'<td class="wrap">{e((j["last_error"] or _result(j))[:160])}</td></tr>' for j in recent]

    event_rows = [
        f'<tr><td>{e(ev["source"])}</td><td class="mono">{e(ev["event_id"])}</td>'
        f'<td>{e(ev["client_slug"] or "unrouted")}</td><td>{ago(ev["received_at"])}</td></tr>'
        for ev in events]

    outbox_rows = [
        f'<tr><td>{e(o["provider"])}</td><td>{e(o.get("to") or o.get("id"))}</td>'
        f'<td class="wrap">{e(o.get("subject") or o.get("body") or o.get("text") or o.get("stage") or o.get("op"))}</td></tr>'
        for o in outbox()]

    pay_rows = [
        f'<tr><td class="mono">{e(p["stripe_id"])}</td><td>{e(p["client_slug"])}</td>'
        f'<td>{badge(p["status"])}</td><td>${p["amount_cents"] / 100:,.2f}</td>'
        f'<td>{"$%.2f" % (p["refunded_cents"] / 100) if p["refunded_cents"] else ""}</td></tr>'
        for p in payments]

    opt_rows = [
        f'<tr><td>{e(o["client_slug"])}</td><td>{e(o["address"])}</td><td>{e(o["keyword"])}</td>'
        f'<td>{ago(o["created_at"])}</td></tr>' for o in opt_outs]

    alert_html = "".join(f'<div class="flash" style="background:#fde8e6;border-color:#f5c2bd">'
                         f'{e(a["message"])} <small>({ago(a["first_at"])})</small></div>'
                         for a in alerts)
    flash = f'<div class="flash">{e(msg)}</div>' if msg else ""
    client_opts_forms = "".join(f'<option value="{e(c["slug"])}">{e(c["name"])}</option>'
                                for c in clients)

    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>leadpipe ops</title><style>{CSS}</style></head><body>
<header><b>leadpipe</b>
<span class="meta">{len(live)}/{len(workers)} workers up</span>
<span class="meta">oldest due job: {ago(oldest) if oldest else "none waiting"}</span>
<span style="flex:1"></span>{filt}
<a href="" style="font-size:13px">Refresh</a></header>
<main>
{flash}{alert_html}
<section><h2>Jobs</h2><div class="counts">{count_html}</div></section>

<section><h2>Needs a person <small>held = we don't know if it went out; dead = gave up</small></h2>
{attention_html}</section>

<div class="row">
<section><h2>Send a test lead <small>goes through the signed webhook</small></h2>
<form class="stack" method="post" action="/ops/test/lead">
<label>Client<select name="client">{client_opts_forms}</select></label>
<label>Name<input name="name" value="Dana Ruiz" required></label>
<div class="two"><label>Email<input name="email" type="email" value="dana@example.com"></label>
<label>Phone<input name="phone" value="+15557654321"></label></div>
<div class="two"><label>Lead id (reuse one to test a duplicate)<input name="lead_id" placeholder="random"></label>
<label>Timezone<input name="tz" value="America/New_York"></label></div>
<button class="primary">Send lead</button></form></section>

<section><h2>Simulate an inbound text <small>signed like Twilio</small></h2>
<form class="stack" method="post" action="/ops/test/sms">
<label>To client<select name="client">{client_opts_forms}</select></label>
<label>From<input name="from_" value="+15557654321" required></label>
<label>Message<input name="body" value="STOP" required></label>
<div class="two"><button class="primary">Send text</button>
<button name="reply" value="1" title="Sends &quot;Can you come Tuesday morning?&quot;">Send a real reply</button></div>
</form></section>
</div>

<div class="row">
<section><h2>Workers</h2>
{table(["worker", "job", "last beat", "up since"], worker_rows, "No workers running.")}</section>
<section><h2>Provider outbox <small>what the fake Resend/Twilio/CRM got</small></h2>
{table(["provider", "to", "what"], outbox_rows, "Nothing sent yet." if FAKES_URL else "FAKES_URL not set.")}</section>
</div>

<section><h2>Recent jobs</h2>
{table(["#", "client", "kind", "status", "tries", "when", "note"], recent_rows, "No jobs yet.")}</section>

<section><h2>Webhooks received <small>(source, event id) is the dedup key</small></h2>
{table(["source", "event id", "client", "when"], event_rows, "None yet.")}</section>
<div class="row">
<section><h2>Payments</h2>
{table(["stripe id", "client", "status", "amount", "refunded"], pay_rows, "No Stripe events yet.")}</section>
<section><h2>SMS opt-outs</h2>
{table(["client", "number", "keyword", "when"], opt_rows, "No opt-outs.")}</section>
</div>
</main></body></html>"""
    return HTMLResponse(html)


def _result(j: dict) -> str:
    r = j.get("result") or {}
    if "skipped" in r:
        return f"skipped: {r['skipped']}"
    if r.get("dedup"):
        return "already sent, deduped"
    if r.get("stale"):
        return f"older event, kept {r['kept']}"
    return ""


def back(msg: str, client: str = "") -> RedirectResponse:
    q = httpx.QueryParams({"msg": msg, **({"client": client} if client else {})})
    return RedirectResponse(f"/ops?{q}", status_code=303)


@router.post("/jobs/{job_id}/replay", dependencies=[Depends(auth)])
def replay(job_id: int, not_sent: str = Form("")):
    with tx() as conn:
        ok = ledger.requeue(conn, job_id, not_sent=bool(not_sent))
    return back(f"Job {job_id} requeued." if ok else f"Job {job_id} wasn't held or dead.")


@router.post("/jobs/{job_id}/resolve", dependencies=[Depends(auth)])
def resolve(job_id: int):
    with tx() as conn:
        ok = ledger.mark_done(conn, job_id, "marked sent from ops page")
    return back(f"Job {job_id} marked sent." if ok else f"Job {job_id} wasn't held.")


@router.post("/test/lead", dependencies=[Depends(auth)])
def test_lead(client: str = Form(...), name: str = Form(...), email: str = Form(""),
              phone: str = Form(""), lead_id: str = Form(""), tz: str = Form("")):
    with tx() as conn:
        c = conn.execute("select webhook_secret from clients where slug = %s",
                         (client,)).fetchone()
    if c is None:
        return back("Unknown client.")
    lead = {"id": lead_id or f"T{uuid.uuid4().hex[:6]}", "name": name, "email": email or None,
            "phone": phone or None, "tz": tz or None, "source": "ops page"}
    body = json.dumps(lead).encode()
    ts = int(time.time())
    r = httpx.post(f"{SELF_URL}/hooks/leads/{client}", content=body, timeout=5, headers={
        "content-type": "application/json", "x-leadpipe-timestamp": str(ts),
        "x-leadpipe-signature": signing.sign_lead(c["webhook_secret"], body, ts)})
    return back(f"Lead {lead['id']}: {r.status_code} {r.json().get('status', r.text)}")


@router.post("/test/sms", dependencies=[Depends(auth)])
def test_sms(client: str = Form(...), from_: str = Form(...), body: str = Form(""),
             reply: str = Form("")):
    if reply:
        body = "Can you come Tuesday morning?"
    with tx() as conn:
        c = conn.execute("select sms_number from clients where slug = %s", (client,)).fetchone()
    form = {"MessageSid": "SM" + uuid.uuid4().hex, "From": from_,
            "To": (c or {}).get("sms_number") or "", "Body": body}
    url = settings.public_base_url.rstrip("/") + "/hooks/twilio/sms"
    r = httpx.post(f"{SELF_URL}/hooks/twilio/sms", data=form, timeout=5, headers={
        "x-twilio-signature": signing.sign_twilio(settings.twilio_auth_token, url, form)})
    return back(f'Text "{body}" from {from_}: {r.status_code}')
