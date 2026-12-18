# leadpipe

Background workers for lead follow-up: take in leads by webhook, update the CRM, send the
welcome email and texts, react to Stripe payment events, and handle STOP and replies over SMS.
Python 3.12, Postgres, FastAPI for the webhook side. No paid services needed to run it
locally; `fakes/` stands in for Resend, Twilio, the CRM and Slack.

The main goal is that it keeps doing the right thing when a process gets killed
halfway through a job.

3-minute demo and write-up: https://leadpipe-demo.vercel.app

![architecture](docs/architecture.png)

```
form / Stripe / Twilio ──> api (verify signature, record event, enqueue) ──> jobs table
                                                                             │
                     worker 1..n  <── one worker per client (advisory lock) ─┘
                        │
                        ├─ CRM upsert        (idempotent, keyed on lead id)
                        ├─ email via Resend  (Idempotency-Key = job key)
                        ├─ SMS via Twilio    (at most once, see below)
                        └─ alerts            (Slack webhook)
```

## Running it

```sh
docker compose up -d --build        # db, api, 2 workers, monitor, fake providers
uv run python scripts/seed.py       # adds a demo client "acme"
uv run python scripts/send_lead.py acme L1 "Dana Ruiz" dana@example.com +15557654321
curl localhost:8101/_log            # what the "providers" received
curl localhost:8100/status          # job counts, worker heartbeats, backlog age
```

Tests need a Postgres on 5434 (`docker compose up -d db` is enough):

```sh
uv sync
uv run pytest -q
uv run python scripts/chaos.py --leads 300 --workers 3 --kills 25
```

## How a webhook ends up processed once

1. The API checks the signature first (HMAC-SHA256 with a timestamp for our lead hook, the
   `Stripe-Signature` scheme for Stripe, Twilio's own HMAC-SHA1 for SMS). Old timestamps are
   rejected, so a captured request can't be replayed later.
2. In one transaction it inserts into `inbound_events` (primary key `source, event_id`) and
   enqueues a job with a unique `idem_key`. A redelivery hits the primary key, gets a 2xx and
   creates nothing.
3. A worker claims the job with `FOR UPDATE SKIP LOCKED` and a lease. Workers renew the lease
   from a heartbeat thread. If the worker dies the lease runs out and the job goes back on the
   queue. Completing a job is fenced on `worker_id`, so a worker that lost its lease can't
   overwrite the result.
4. Jobs that only write to our own tables commit their writes and the "done" in the same
   transaction. Jobs that call a provider go through `effects.py`: record "started", call the
   provider with the job's key as the idempotency key, then record "sent" and finish the job
   together. If we crash in between, the retry sends the same key and Resend/the CRM return the
   original result.

Twilio has no idempotency key for messages. If an SMS send was interrupted after the request
went out (a timeout, or the worker was killed), we can't know whether the text was delivered,
so the job is **held** and an alert goes out rather than texting someone twice. Someone checks
the Twilio log and either closes it (`POST /jobs/{id}/resolve`) or resends it
(`POST /jobs/{id}/replay?not_sent=true`). If Twilio answered with an error status, nothing was
sent and the job just retries.

## One worker per client

Before working on a client's jobs a worker takes `pg_try_advisory_lock(7301, hashtext(client))`
on its own dedicated connection. Other workers skip that client and move on to the next one.
Because it's a session lock, a SIGKILLed worker's lock goes away when its connection drops, so
nothing has to clean it up.

## Retries

Adapters don't retry themselves. They raise `RateLimited`, `Transient` or `Permanent` and the
worker decides:

- 429: requeue after `Retry-After` (seconds or HTTP date). Doesn't use up an attempt.
- 5xx, 408, timeouts: exponential backoff with full jitter, 8 attempts, then dead plus an alert.
- other 4xx, missing handler, bad data: dead straight away.

## Stripe

Handles `checkout.session.completed`, `payment_intent.succeeded/payment_failed`,
`charge.refunded` (partial and full), `charge.dispute.created/closed` and
`customer.subscription.updated/deleted`. Stripe doesn't promise delivery order, so payments
only move forward (paid → refunded → disputed, never back) and subscriptions go by event time.
`test_late_success_does_not_undo_refund` covers the case that bites people.

Events are routed to a client by `metadata.client` on the object. Events without one are
stored and acknowledged but not processed.

## SMS

- STOP, STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT (any case) record an opt-out for that client
  and cancel anything queued for that number. START/UNSTOP brings them back.
- Opt-outs are checked again right before sending, not only when the job is created.
- Texts only go out 8am–9pm in the lead's timezone; outside that they're deferred.
- Any other reply means a person should take over: the lead is flagged `human_owner`, queued
  automated texts are cancelled, the CRM is moved to "replied", and an alert goes out with the
  number masked.

A2P 10DLC brand/campaign registration is a Twilio console job and isn't something this code
does. The first text includes "Reply STOP to opt out" because the campaign needs it.

## Health and alerts

- `GET /healthz` (process up), `GET /readyz` (can reach Postgres), `GET /status`.
- Workers write to `heartbeats` and touch a file the Docker healthcheck looks at.
- `python -m leadpipe.monitor` alerts on: no workers, a worker that stopped beating, the
  oldest due job waiting more than 5 minutes, and dead or held jobs. Each problem alerts once,
  repeats hourly while it's still happening, and sends "resolved" when it clears. It posts
  straight to the webhook instead of going through the queue, since a stuck queue is one of
  the things it checks.

## Deploying without Docker

`deploy/systemd/` has units for the API, a templated worker (`leadpipe-worker@1`,
`leadpipe-worker@2`…) and a 30-second timer for the monitor. Workers get SIGTERM, finish the
job they're on and exit; after 30 seconds systemd kills them and the lease expiry takes over.
`Restart=always` brings them back.

## Crash test

`scripts/chaos.py` starts the API, fake providers and 3 workers against a scratch database.
The providers are set to be flaky: 429s, 5% errors, the odd hung request. It sends 300 leads,
each delivered 1–3 times, while SIGKILLing a random worker every second or so, then checks the
results. Last run (`docs/chaos-run.txt`):

```
sent 300 leads, killed 25 workers
webhooks stored: 300 (from 300 leads, duplicates dropped)
emails: 300 to 300 leads, max per lead 1
crm contacts: 300
texts: 300 to 300 leads, max per lead 1
texts held for a person: 4 (4 had actually gone out, so an automatic resend would have double-texted)
```

CI runs the same script with 150 leads on every PR.

## Known gaps

- A held SMS needs a person. Twilio's message list API could be used to reconcile it
  automatically (match on To and a time window); I haven't built that.
- Alerts are at-least-once. After a crash you can get the same Slack message twice.
- No admin UI; replay and resolve are API calls with a bearer token.
- `hashtext()` can collide, which would make two clients share a lock. That only costs
  throughput, not correctness.
