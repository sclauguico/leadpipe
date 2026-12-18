-- Applied on startup by `python -m leadpipe.migrate`. Everything here is idempotent.

create table if not exists clients (
    slug            text primary key,
    name            text not null,
    webhook_secret  text not null,
    from_email      text not null,
    sms_number      text unique,
    paused          boolean not null default false,
    created_at      timestamptz not null default now()
);

-- Every webhook we accept lands here first. The primary key is what makes a
-- redelivered webhook a no-op.
create table if not exists inbound_events (
    source       text not null,
    event_id     text not null,
    client_slug  text references clients(slug),
    received_at  timestamptz not null default now(),
    payload      jsonb not null,
    primary key (source, event_id)
);

do $$ begin
    create type job_status as enum ('queued', 'running', 'done', 'dead', 'cancelled', 'held');
exception when duplicate_object then null; end $$;

create table if not exists jobs (
    id               bigserial primary key,
    client_slug      text not null references clients(slug),
    kind             text not null,
    idem_key         text not null unique,
    payload          jsonb not null default '{}',
    status           job_status not null default 'queued',
    attempts         int not null default 0,
    max_attempts     int not null default 8,
    run_after        timestamptz not null default now(),
    lease_until      timestamptz,
    worker_id        text,
    last_error       text,
    result           jsonb,
    created_at       timestamptz not null default now(),
    updated_at       timestamptz not null default now()
);

create index if not exists jobs_due on jobs (client_slug, run_after) where status = 'queued';
create index if not exists jobs_running on jobs (lease_until) where status = 'running';

-- One row per outbound side effect, keyed by the job that caused it.
-- `state = 'sent'` means the provider accepted it.
create table if not exists effects (
    job_id       bigint primary key references jobs(id),
    provider     text not null,
    state        text not null check (state in ('started', 'sent')),
    provider_id  text,
    started_at   timestamptz not null default now(),
    sent_at      timestamptz
);

create table if not exists leads (
    id            text not null,
    client_slug   text not null references clients(slug),
    email         text,
    phone         text,
    name          text,
    source        text,
    tz            text not null default 'America/New_York',
    stage         text not null default 'new',
    human_owner   boolean not null default false,
    created_at    timestamptz not null default now(),
    primary key (client_slug, id)
);

create table if not exists opt_outs (
    client_slug  text not null references clients(slug),
    channel      text not null check (channel in ('sms', 'email')),
    address      text not null,
    keyword      text,
    created_at   timestamptz not null default now(),
    primary key (client_slug, channel, address)
);

create table if not exists payments (
    stripe_id        text primary key,
    client_slug      text not null references clients(slug),
    lead_id          text,
    kind             text not null,
    status           text not null,
    amount_cents     bigint not null default 0,
    refunded_cents   bigint not null default 0,
    currency         text not null default 'usd',
    -- Stripe doesn't guarantee delivery order; ignore anything older than this.
    last_event_at    timestamptz not null,
    updated_at       timestamptz not null default now()
);

create table if not exists heartbeats (
    worker_id     text primary key,
    host          text not null,
    pid           int not null,
    started_at    timestamptz not null,
    beat_at       timestamptz not null,
    current_job   bigint
);

create table if not exists alerts (
    key         text primary key,
    message     text not null,
    first_at    timestamptz not null default now(),
    last_sent   timestamptz not null default now(),
    resolved_at timestamptz
);
