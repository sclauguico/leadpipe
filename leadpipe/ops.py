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
:root { --ink:#1d1f23; --soft:#626873; --faint:#9298a2; --rule:#e8eaed; --bg:#f6f7f8;
  --card:#fff; --ok:#1a7f4b; --warn:#a15c00; --bad:#b42318; --blue:#2f5bd3; }
* { box-sizing:border-box }
body { margin:0; font:14px/1.5 ui-sans-serif,-apple-system,"Segoe UI",sans-serif;
  color:var(--ink); background:var(--bg) }
a { color:inherit }
header { background:var(--card); border-bottom:1px solid var(--rule); position:sticky; top:0; z-index:2 }
header .in { max-width:1120px; margin:0 auto; padding:16px 32px; display:flex; gap:20px;
  align-items:center; flex-wrap:wrap }
header b { font-size:16px; letter-spacing:-.01em }
.meta { color:var(--soft); font-size:13px }
.live { display:inline-flex; align-items:center; gap:6px; font-size:13px; color:var(--soft);
  cursor:pointer; user-select:none }
main { max-width:1120px; margin:0 auto; padding:32px 32px 80px; display:grid; gap:32px }
.row { display:grid; gap:24px; grid-template-columns:repeat(auto-fit,minmax(360px,1fr));
  align-items:start }
section { background:var(--card); border:1px solid var(--rule); border-radius:10px; min-width:0 }
section > h2 { font-size:14px; font-weight:600; margin:0; padding:18px 22px 0;
  display:flex; justify-content:space-between; align-items:baseline; gap:12px }
section > h2 small { font-weight:normal; color:var(--faint); font-size:12px }
section > .body { padding:14px 22px 20px }
.scroll { overflow-x:auto; margin:0 -22px }
table { border-collapse:collapse; width:100% }
td, th { padding:11px 22px; border-top:1px solid var(--rule); text-align:left;
  vertical-align:top; white-space:nowrap }
th { font-weight:500; color:var(--faint); font-size:12px; border-top:0; padding-top:4px }
td.wrap { white-space:normal; min-width:220px; color:var(--soft); font-size:13px }
.mono { font:12.5px ui-monospace,Menlo,monospace }
.pill { display:inline-block; padding:2px 9px; border-radius:10px; font-size:12px;
  background:#eef0f3; color:var(--soft) }
.s-done { background:#e6f4ec; color:var(--ok) } .s-running { background:#e8eefc; color:var(--blue) }
.s-held { background:#fff1db; color:var(--warn) } .s-dead { background:#fde8e6; color:var(--bad) }
.s-cancelled { color:var(--faint) }
.stats { display:grid; grid-template-columns:repeat(6,1fr); gap:8px }
.stats div { padding:4px 0 }
.stats b { display:block; font-size:28px; font-weight:600; letter-spacing:-.02em; line-height:1.2 }
.stats span { color:var(--soft); font-size:13px }
.stats .zero b { color:#c4c8ce }
.workers { display:flex; flex-wrap:wrap; gap:8px 18px; margin-top:18px; padding-top:16px;
  border-top:1px solid var(--rule); font-size:13px; color:var(--soft) }
.dot { width:8px; height:8px; border-radius:50%; display:inline-block; margin-right:7px;
  background:var(--ok) } .dot.stale { background:var(--bad) }
.card { padding:16px 0; border-top:1px solid var(--rule); display:grid; gap:10px }
.card:first-child { border-top:0; padding-top:4px } .card:last-child { padding-bottom:0 }
.card .top { display:flex; gap:12px; align-items:center; flex-wrap:wrap }
.card .why { color:var(--soft); font-size:13px; overflow-wrap:anywhere; max-width:780px }
.card .actions { display:flex; gap:10px; flex-wrap:wrap }
.calm { display:flex; align-items:center; gap:10px; color:var(--soft); padding:2px 0 }
.calm::before { content:""; width:8px; height:8px; border-radius:50%; background:var(--ok) }
form.inline { display:inline }
form.stack { display:grid; gap:14px }
label { font-size:12px; color:var(--soft); display:grid; gap:5px }
input, select { font:inherit; padding:9px 11px; border:1px solid #d5d9de; border-radius:6px;
  background:#fff; min-width:0; width:100% }
input:focus, select:focus { outline:2px solid #c9d6f7; border-color:var(--blue) }
button { font:inherit; font-size:13px; font-weight:500; padding:8px 14px; border-radius:6px;
  cursor:pointer; border:1px solid #d5d9de; background:#fff; color:var(--ink); min-height:38px }
button.primary { background:var(--ink); color:#fff; border-color:var(--ink) }
button:hover { border-color:var(--ink) }
.two { display:grid; grid-template-columns:1fr 1fr; gap:12px }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:4px }
.empty { color:var(--faint); padding:8px 0 }
.flash { background:#eef3fe; border:1px solid #d3defa; padding:12px 16px; border-radius:8px;
  transition:opacity .6s }
.alert { background:#fdf0ee; border:1px solid #f6d3ce; padding:12px 16px; border-radius:8px }
.tabs { display:flex; gap:4px; padding:14px 22px 0; border-bottom:1px solid var(--rule);
  overflow-x:auto }
.tabs a { padding:8px 12px 12px; text-decoration:none; color:var(--soft); font-size:13px;
  border-bottom:2px solid transparent; margin-bottom:-1px; white-space:nowrap }
.tabs a.on { color:var(--ink); border-color:var(--ink); font-weight:500 }
.tabs a span { color:var(--faint); margin-left:4px }
.tabbody { padding:6px 22px 14px }
.tabbody .scroll { margin:0 -22px }
.tabbody tr:first-child td { border-top:0 }
@media (max-width:700px) {
  header .in, main { padding-left:16px; padding-right:16px } main { padding-top:20px; gap:20px }
  .row { grid-template-columns:1fr; gap:20px }
  .stats { grid-template-columns:repeat(3,1fr); row-gap:14px }
  section > h2 { display:block; padding:16px 18px 0 } section > h2 small { display:block; margin-top:2px }
  section > .body { padding:12px 18px 18px } .scroll, .tabbody .scroll { margin:0 -18px }
  td, th { padding:10px 18px } .tabs { padding:10px 14px 0 } .tabbody { padding:4px 18px 12px }
  .two { grid-template-columns:1fr }
  .card .actions button { flex:1 } }
"""

JS = """
const box = document.getElementById('live');
box.checked = localStorage.getItem('lp-live') !== 'off';
box.onchange = () => localStorage.setItem('lp-live', box.checked ? 'on' : 'off');
setInterval(() => {
  const busy = document.activeElement && ['INPUT', 'SELECT'].includes(document.activeElement.tagName);
  if (box.checked && !busy) location.reload();
}, 4000);
const tz = document.getElementById('tz');
if (tz && !tz.value) tz.value = Intl.DateTimeFormat().resolvedOptions().timeZone;
const f = document.querySelector('.flash');
if (f) setTimeout(() => { f.style.opacity = 0; setTimeout(() => f.remove(), 700); }, 4000);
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
                   '<button title="The provider log shows it went out">Mark as sent</button></form>')
        out.append(f'<form class="inline" method="post" action="/ops/jobs/{j["id"]}/replay">'
                   '<input type="hidden" name="not_sent" value="1">'
                   '<button title="The provider log shows it did not go out">Not sent, resend</button></form>')
    if j["status"] == "dead":
        out.append(f'<form class="inline" method="post" action="/ops/jobs/{j["id"]}/replay">'
                   '<button>Replay</button></form>')
    return " ".join(out)


def outbox() -> list[dict]:
    if not FAKES_URL:
        return []
    try:
        return httpx.get(f"{FAKES_URL}/_log", timeout=2).json()[-20:][::-1]
    except httpx.HTTPError:
        return []


TABS = [("jobs", "Jobs"), ("sent", "Sent"), ("webhooks", "Webhooks"),
        ("payments", "Payments"), ("optouts", "Opt-outs")]


@router.get("", response_class=HTMLResponse, dependencies=[Depends(auth)])
def page(msg: str = "", client: str = "", tab: str = "jobs"):
    c = {"c": client}
    where = "(%(c)s = '' or client_slug = %(c)s)"
    with tx() as conn:
        clients = conn.execute("select slug, name, sms_number from clients order by slug").fetchall()
        counts = {r["status"]: r["n"] for r in conn.execute(
            f"select status::text, count(*) as n from jobs where {where} group by 1", c).fetchall()}
        workers = conn.execute("select * from heartbeats order by started_at").fetchall()
        attention = conn.execute(
            f"select * from jobs where status in ('held', 'dead') and {where} "
            "order by updated_at desc limit 50", c).fetchall()
        recent = conn.execute(
            f"select * from jobs where {where} order by updated_at desc, id desc limit 12", c).fetchall()
        events = conn.execute(
            f"select * from inbound_events where {where} order by received_at desc limit 25",
            c).fetchall()
        opt_outs = conn.execute(
            f"select * from opt_outs where {where} order by created_at desc limit 25", c).fetchall()
        payments = conn.execute(
            f"select * from payments where {where} order by updated_at desc limit 25", c).fetchall()
        alerts = conn.execute(
            "select * from alerts where resolved_at is null order by first_at desc").fetchall()
        oldest = conn.execute(
            "select min(run_after) as t from jobs where status = 'queued' and run_after <= now()"
        ).fetchone()["t"]
        tab_counts = {
            "webhooks": conn.execute(f"select count(*) as n from inbound_events where {where}", c).fetchone()["n"],
            "payments": conn.execute(f"select count(*) as n from payments where {where}", c).fetchone()["n"],
            "optouts": conn.execute(f"select count(*) as n from opt_outs where {where}", c).fetchone()["n"],
        }
    sent = outbox()
    tab_counts["jobs"] = sum(counts.values())
    tab_counts["sent"] = len(sent)

    now = datetime.now(UTC)
    live = [w for w in workers if (now - w["beat_at"]).total_seconds() < 90]
    qs = lambda **kw: str(httpx.QueryParams({k: v for k, v in {"client": client, "tab": tab, **kw}.items() if v}))  # noqa: E731

    client_opts = "".join(
        f'<option value="{e(x["slug"])}"{" selected" if x["slug"] == client else ""}>'
        f'{e(x["name"])}</option>' for x in clients)
    filt = (f'<form method="get" class="inline"><input type="hidden" name="tab" value="{e(tab)}">'
            f'<select name="client" onchange="this.form.submit()" style="width:auto">'
            f'<option value="">All clients</option>{client_opts}</select></form>')

    stats = "".join(
        f'<div class="{"zero" if not counts.get(s) else ""}"><b>{counts.get(s, 0)}</b>'
        f'<span>{s}</span></div>'
        for s in ["queued", "running", "done", "held", "dead", "cancelled"])
    worker_html = "".join(
        f'<span><span class="dot{"" if w in live else " stale"}"></span>'
        f'<span class="mono">{e(w["worker_id"])}</span> · '
        f'{"job " + str(w["current_job"]) if w["current_job"] else "idle"} · beat {ago(w["beat_at"])}</span>'
        for w in workers) or '<span><span class="dot stale"></span>No workers running</span>'

    attention_html = "".join(
        f'<div class="card"><div class="top"><b>Job {j["id"]}</b>{badge(j["status"])}'
        f'<span class="mono">{e(j["kind"])}</span><span class="meta">{e(j["client_slug"])} · '
        f'{ago(j["updated_at"])}</span></div>'
        f'<div class="why">{e((j["last_error"] or "")[:300])}</div>'
        f'<div class="actions">{job_actions(j)}</div></div>' for j in attention
    ) or '<div class="calm">Nothing waiting on you.</div>'

    if tab == "sent":
        rows = [f'<tr><td>{e(o["provider"])}</td><td>{e(o.get("to") or o.get("id"))}</td>'
                f'<td class="wrap">{e(o.get("subject") or o.get("body") or o.get("text") or o.get("stage") or o.get("op"))}</td></tr>'
                for o in sent]
        body = table(["provider", "to", "what"], rows,
                     "Nothing sent yet." if FAKES_URL else "FAKES_URL not set.")
    elif tab == "webhooks":
        rows = [f'<tr><td>{e(ev["source"])}</td><td class="mono">{e(ev["event_id"])}</td>'
                f'<td>{e(ev["client_slug"] or "unrouted")}</td><td>{ago(ev["received_at"])}</td></tr>'
                for ev in events]
        body = table(["source", "event id (dedup key)", "client", "when"], rows, "None yet.")
    elif tab == "payments":
        rows = [f'<tr><td class="mono">{e(p["stripe_id"])}</td><td>{e(p["client_slug"])}</td>'
                f'<td>{badge(p["status"])}</td><td>${p["amount_cents"] / 100:,.2f}</td>'
                f'<td>{"$%.2f" % (p["refunded_cents"] / 100) if p["refunded_cents"] else ""}</td></tr>'
                for p in payments]
        body = table(["stripe id", "client", "status", "amount", "refunded"], rows, "No Stripe events yet.")
    elif tab == "optouts":
        rows = [f'<tr><td>{e(o["client_slug"])}</td><td>{e(o["address"])}</td>'
                f'<td>{e(o["keyword"])}</td><td>{ago(o["created_at"])}</td></tr>' for o in opt_outs]
        body = table(["client", "number", "keyword", "when"], rows, "No opt-outs.")
    else:
        tab = "jobs"
        rows = [f'<tr><td>{j["id"]}</td><td>{e(j["client_slug"])}</td><td class="mono">{e(j["kind"])}</td>'
                f'<td>{badge(j["status"])}</td><td>{j["attempts"]}</td>'
                f'<td>{ago(j["run_after"]) if j["status"] == "queued" else ago(j["updated_at"])}</td>'
                f'<td class="wrap">{e((j["last_error"] or _result(j))[:160])}</td></tr>' for j in recent]
        body = table(["#", "client", "kind", "status", "tries", "when", "note"], rows, "No jobs yet.")

    tabs = "".join(
        f'<a href="/ops?{qs(tab=k)}" class="{"on" if k == tab else ""}">{label}'
        f'<span>{tab_counts.get(k, "")}</span></a>' for k, label in TABS)

    alert_html = "".join(f'<div class="alert">{e(a["message"])} '
                         f'<span class="meta">· {ago(a["first_at"])}</span></div>' for a in alerts)
    flash = f'<div class="flash">{e(msg)}</div>' if msg else ""
    client_opts_forms = "".join(f'<option value="{e(x["slug"])}">{e(x["name"])}</option>'
                                for x in clients)

    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>leadpipe ops</title><style>{CSS}</style></head><body>
<header><div class="in"><b>leadpipe</b>
<span class="meta">{len(live)} of {len(workers)} workers up · oldest due job: {ago(oldest) if oldest else "none waiting"}</span>
<span style="flex:1"></span>
<label class="live"><input type="checkbox" id="live" style="width:auto"> Live</label>
{filt}</div></header>
<main>
{flash}{alert_html}
<section><h2>Jobs</h2><div class="body"><div class="stats">{stats}</div>
<div class="workers">{worker_html}</div></div></section>

<section><h2>Needs a person <small>held: we can't tell if it went out · dead: retries used up</small></h2>
<div class="body">{attention_html}</div></section>

<div class="row">
<section><h2>Send a test lead <small>through the signed webhook</small></h2>
<div class="body"><form class="stack" method="post" action="/ops/test/lead">
<label>Client<select name="client">{client_opts_forms}</select></label>
<label>Name<input name="name" value="Dana Ruiz" required></label>
<div class="two"><label>Email<input name="email" type="email" value="dana@example.com"></label>
<label>Phone<input name="phone" value="+15557654321"></label></div>
<div class="two"><label>Lead id <input name="lead_id" placeholder="random; reuse one to test a duplicate"></label>
<label>Timezone <input name="tz" id="tz" placeholder="America/New_York"></label></div>
<div class="btns"><button class="primary">Send lead</button></div></form></div></section>

<section><h2>Simulate an inbound text <small>signed the way Twilio signs it</small></h2>
<div class="body"><form class="stack" method="post" action="/ops/test/sms">
<label>To client<select name="client">{client_opts_forms}</select></label>
<label>From<input name="from_" value="+15557654321" required></label>
<label>Message<input name="body" value="STOP"></label>
<div class="btns"><button class="primary">Send text</button>
<button name="reply" value="1" title="Sends &quot;Can you come Tuesday morning?&quot;">Send a real reply instead</button></div>
</form></div></section>
</div>

<section><h2>Activity</h2><nav class="tabs">{tabs}</nav>
<div class="tabbody">{body}</div></section>
</main><script>{JS}</script></body></html>"""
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


def back(msg: str, tab: str = "") -> RedirectResponse:
    q = httpx.QueryParams({"msg": msg, **({"tab": tab} if tab else {})})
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
    status = r.json().get("status", r.text)
    if status == "duplicate":
        return back(f"Lead {lead['id']} was already received, so nothing new was queued.", "webhooks")
    return back(f"Lead {lead['id']} accepted ({r.status_code}).", "sent")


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
    return back(f'Text "{body}" from {from_} received ({r.status_code}).', "jobs")
