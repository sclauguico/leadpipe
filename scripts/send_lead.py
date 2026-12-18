"""Send a signed lead webhook, the way a form integration would.

    uv run python scripts/send_lead.py acme L100 "Dana Ruiz" dana@example.com +15557654321
"""

import json
import sys
import time

import httpx

sys.path.insert(0, __file__.rsplit("/scripts/", 1)[0])
from leadpipe.signing import sign_lead  # noqa: E402

client, lead_id, name, email, phone = (sys.argv[1:] + [None] * 5)[:5]
secret = f"{client}-demo-secret"
body = json.dumps({"id": lead_id, "name": name, "email": email, "phone": phone,
                   "source": "website"}).encode()
ts = int(time.time())
r = httpx.post(f"http://localhost:8100/hooks/leads/{client}", content=body, headers={
    "content-type": "application/json",
    "x-leadpipe-timestamp": str(ts),
    "x-leadpipe-signature": sign_lead(secret, body, ts),
})
print(r.status_code, r.text)
