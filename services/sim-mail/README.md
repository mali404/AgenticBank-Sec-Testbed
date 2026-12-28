# services/sim-mail

A tiny in-repo mailbox service (FastAPI + Postgres `sim_mail` schema); no SMTP relay.

Planned as a service (SPEC §3.4). Today `agenticbank_gateway.sims.Mailbox` is an in-process inbox and outbox. It has no API and stores nothing.
