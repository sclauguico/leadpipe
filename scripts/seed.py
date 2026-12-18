"""Add a demo client. Safe to run twice."""

import sys

import psycopg

url = sys.argv[1] if len(sys.argv) > 1 else "postgresql://leadpipe:leadpipe@localhost:5434/leadpipe"
with psycopg.connect(url) as conn:
    conn.execute(
        "insert into clients (slug, name, webhook_secret, from_email, sms_number) values "
        "('acme', 'Acme Roofing', 'acme-demo-secret', 'hello@acme-roofing.test', '+15550001111') "
        "on conflict do nothing"
    )
print("seeded acme")
