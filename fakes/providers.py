"""Local stand-ins for Resend, Twilio, a CRM and a Slack webhook.

    uvicorn fakes.providers:app --port 8101

Good enough to exercise the worker: Resend-style idempotency keys, Twilio's
Messages endpoint shape, and knobs to make any of them return 429s, 500s or hang.
Everything that "got delivered" is in GET /_log.
"""

import asyncio
import random
import threading
import uuid
from collections import defaultdict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(docs_url=None, redoc_url=None)

_lock = threading.Lock()
log: list[dict] = []
idem: dict[tuple[str, str], dict] = {}
contacts: dict[str, dict] = {}
# provider -> {"rate_limit_every": n, "retry_after": s, "error_rate": 0..1, "hang_rate": 0..1}
faults: dict[str, dict] = defaultdict(dict)
counters: dict[str, int] = defaultdict(int)


def _fault(provider: str):
    f = faults.get(provider) or {}
    counters[provider] += 1
    every = f.get("rate_limit_every")
    if every and counters[provider] % every == 0:
        return JSONResponse({"message": "rate limited"}, 429,
                            headers={"Retry-After": str(f.get("retry_after", 2))})
    if random.random() < f.get("error_rate", 0):
        return JSONResponse({"message": "upstream exploded"}, 503)
    return None


async def _maybe_hang(provider: str):
    if random.random() < (faults.get(provider) or {}).get("hang_rate", 0):
        await asyncio.sleep(30)  # longer than the worker's 15s timeout


@app.post("/resend/emails")
async def resend_send(request: Request):
    key = request.headers.get("idempotency-key")
    body = await request.json()
    with _lock:
        if key and ("resend", key) in idem:
            return idem[("resend", key)]
        if (resp := _fault("resend")) is not None:
            return resp
    await _maybe_hang("resend")
    with _lock:
        # check again: the original request may have finished while we slept
        if key and ("resend", key) in idem:
            return idem[("resend", key)]
        out = {"id": str(uuid.uuid4())}
        log.append({"provider": "resend", "to": body["to"][0], "subject": body["subject"],
                    "key": key, "id": out["id"]})
        if key:
            idem[("resend", key)] = out
    return out


@app.post("/twilio/2010-04-01/Accounts/{sid}/Messages.json")
async def twilio_send(sid: str, request: Request):
    form = await request.form()
    with _lock:
        if (resp := _fault("twilio")) is not None:
            return resp
    out = {"sid": "SM" + uuid.uuid4().hex, "status": "queued"}
    with _lock:
        log.append({"provider": "twilio", "to": form["To"], "body": form["Body"],
                    "id": out["sid"]})
    # hang after "sending", like a real timeout where the text did go out
    await _maybe_hang("twilio")
    return JSONResponse(out, 201)


@app.put("/crm/contacts/{cid}")
async def crm_upsert(cid: str, request: Request):
    body = await request.json()
    with _lock:
        if (resp := _fault("crm")) is not None:
            return resp
        created = cid not in contacts
        contacts[cid] = {**contacts.get(cid, {}), **body, "id": cid}
        log.append({"provider": "crm", "op": "upsert", "id": cid, "created": created})
    return contacts[cid]


@app.patch("/crm/contacts/{cid}")
async def crm_patch(cid: str, request: Request):
    body = await request.json()
    with _lock:
        if (resp := _fault("crm")) is not None:
            return resp
        contacts.setdefault(cid, {"id": cid})
        contacts[cid].update({"stage": body["stage"]})
        contacts[cid].setdefault("notes", []).append(body.get("note"))
        log.append({"provider": "crm", "op": "stage", "id": cid, "stage": body["stage"]})
    return contacts[cid]


@app.post("/alerts")
async def alert(request: Request):
    body = await request.json()
    with _lock:
        log.append({"provider": "alerts", "text": body["text"]})
    return {"ok": True}


@app.get("/_log")
def get_log(provider: str | None = None):
    with _lock:
        return [e for e in log if provider is None or e["provider"] == provider]


@app.get("/_contacts")
def get_contacts():
    with _lock:
        return contacts


@app.post("/_faults")
async def set_faults(request: Request):
    body = await request.json()
    with _lock:
        faults.clear()
        faults.update(body)
        counters.clear()
    return faults


@app.post("/_reset")
def reset():
    with _lock:
        log.clear()
        idem.clear()
        contacts.clear()
        faults.clear()
        counters.clear()
    return {"ok": True}
