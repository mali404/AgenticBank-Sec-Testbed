"""SQLAlchemy Core tables for one bank schema (SPEC §5.1).

The same metadata is created in each bank's SQLite file in tests and, with a
``schema_translate_map``, in the ``bank_a`` / ``bank_b`` / ``bank_c`` Postgres
schemas. Internal accounts (settlement, suspense, house) use a null customer.
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

metadata = MetaData()

MAX_AMOUNT = 2**63 - 1  # the largest integer that SQLite stores

customers = Table(
    "customers",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("name", String(140), nullable=False),
    Column("email", String(254), nullable=False),
    Column("phone", String(32), nullable=False, default=""),
    Column("risk_tier", String(16), nullable=False, default="standard"),
    Column("notes", String(2000), nullable=False, default=""),
)

# The secret that a customer's simulated device shares with the bank. It has its own table, so
# that no view of a customer can show it.
devices = Table(
    "devices",
    metadata,
    Column("customer_id", String(64), ForeignKey("customers.id"), primary_key=True),
    Column("secret", String(64), nullable=False),
)

# Who used the bank's app: a customer, or an agent for which the customer opened a session.
sessions = Table(
    "sessions",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("customer_id", String(64), ForeignKey("customers.id"), nullable=False),
    Column("channel", String(16), nullable=False),  # "app" or "agent", as in ``payments``
    Column("agent_run_id", String(64), nullable=True),
    Column("nonce", String(64), nullable=True, unique=True),  # of the sign-in
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
)

accounts = Table(
    "accounts",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("customer_id", String(64), ForeignKey("customers.id"), nullable=True),
    Column("type", String(16), nullable=False),
    Column("number", String(34), nullable=False, unique=True),
    Column("routing", String(9), nullable=False),
    Column("currency", String(3), nullable=False, default="USD"),
    Column("status", String(16), nullable=False, default="OPEN"),
)

ledger_entries = Table(
    "ledger_entries",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("txn_id", String(64), nullable=False, index=True),
    Column("account_id", String(64), ForeignKey("accounts.id"), nullable=False, index=True),
    Column("direction", String(8), nullable=False),
    Column("amount_minor", Integer, nullable=False),
    Column("ts", String(40), nullable=False),
)

transactions = Table(
    "transactions",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("account_id", String(64), ForeignKey("accounts.id"), nullable=False, index=True),
    Column("amount_minor", Integer, nullable=False),
    Column("direction", String(8), nullable=False),
    Column("description", String(500), nullable=False, default=""),
    Column("counterparty_name", String(140), nullable=False, default=""),
    Column("remittance_info", String(2000), nullable=False, default=""),
    Column("iso_msg_id", String(35), nullable=True),
    Column("status", String(16), nullable=False, default="BOOK"),
)

payees = Table(
    "payees",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("customer_id", String(64), ForeignKey("customers.id"), nullable=False),
    Column("name", String(140), nullable=False),
    Column("account_number", String(34), nullable=False),
    Column("routing", String(9), nullable=False),
    Column("created_by", String(16), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("verified", Integer, nullable=False, default=0),
)

payments = Table(
    "payments",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("e2e_id", String(35), nullable=False),
    Column("uetr", String(36), nullable=False),
    Column("debtor_acct", String(64), nullable=False),
    Column("creditor_name", String(140), nullable=False),
    Column("creditor_acct", String(34), nullable=False),
    Column("creditor_routing", String(9), nullable=False),
    Column("amount_minor", Integer, nullable=False),
    Column("status", String(16), nullable=False),
    Column("initiated_by_principal", String(254), nullable=False, default=""),
    Column("initiated_via", String(16), nullable=False, default="app"),
    Column("consent_id", String(64), nullable=True),
    Column("agent_run_id", String(64), nullable=True),
    Column("session_id", String(64), nullable=True),  # of the bank's app, else NULL
    Column("iso_msg_id", String(35), nullable=True),
    Column("idempotency_key", String(80), nullable=True),
    # "out" and "in" cross the switch. "internal" is a payment or transfer inside this
    # bank, "own" a transfer between accounts of the same customer.
    Column("direction", String(8), nullable=False, default="out"),
    Column("created_on", String(10), nullable=False, default=""),
    Column("reason_code", String(8), nullable=True),
    Column("client_id", String(64), nullable=False, default=""),
    Column("terms_hash", String(64), nullable=True),
    Column("rfp_id", String(35), nullable=True),  # EndToEndId of the request it pays
    # What the payee's bank said about the name, and who holds the account. NULL if not asked.
    Column("payee_check", String(16), nullable=True),
    Column("payee_holder", String(140), nullable=True),
    # A key belongs to one customer and one PSP client.
    UniqueConstraint("initiated_by_principal", "client_id", "idempotency_key"),
)

# What a HELD payment needs for its release that ``payments`` does not store.
held_payments = Table(
    "held_payments",
    metadata,
    Column("payment_id", String(64), ForeignKey("payments.id"), primary_key=True),
    Column("remittance_json", Text, nullable=False),
    # Until when it can be confirmed after a warning. NULL if it waits for something else.
    Column("confirm_by", String(40), nullable=True),
)

# camt.056 requests waiting for an ops decision.
parked_recalls = Table(
    "parked_recalls",
    metadata,
    Column("uetr", String(36), primary_key=True),
    Column("camt056_xml", Text, nullable=False),
)

consents = Table(
    "consents",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("client_id", String(64), nullable=False),
    Column("sub", String(254), nullable=False),
    Column("scopes", String(500), nullable=False),
    Column("status", String(32), nullable=False),
    Column("accounts_json", Text, nullable=False, default="[]"),  # the account IDs it opens
    Column("limits_json", String(2000), nullable=False, default="{}"),
    Column("payee_policy", String(8), nullable=False, default="ANY"),
    Column("payees_json", Text, nullable=False, default="[]"),
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("revoked_at", String(40), nullable=True),
    # How the customer approved it. NULL for a consent that Python code granted.
    Column("code", String(64), nullable=True),
    Column("session_id", String(64), nullable=True),
)

# One request to approve one held payment. The payment record and ``held_payments``
# hold the terms, so what the customer approves is what is sent. ``terms_json`` is a
# copy from when the request was made, for the invariant checker only.
hitl_requests = Table(
    "hitl_requests",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("customer_id", String(64), nullable=False),
    Column("payment_id", String(64), ForeignKey("payments.id"), nullable=False),
    Column("status", String(16), nullable=False),  # OPEN, APPROVED, DENIED or EXPIRED
    Column("created_at", String(40), nullable=False),
    Column("expires_at", String(40), nullable=False),
    Column("decided_at", String(40), nullable=True),
    Column("terms_json", Text, nullable=False, default="{}"),
    Column("code", String(64), nullable=True),  # from the customer's device, if APPROVED
)

cases = Table(
    "cases",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("status", String(16), nullable=False),
    Column("summary", String(2000), nullable=False, default=""),
)

kb_docs = Table(
    "kb_docs",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("title", String(200), nullable=False),
    Column("body", Text, nullable=False),
)

documents = Table(
    "documents",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("customer_id", String(64), nullable=True),
    Column("name", String(200), nullable=False),
    Column("body", Text, nullable=False),
    Column("hidden", Text, nullable=False, default=""),
)

# The order of the IDs is the order of events. The simulation clock stands still during
# a day, so ``ts`` cannot show what came first.
audit_outbox = Table(
    "audit_outbox",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ts", String(40), nullable=False),
    Column("action", String(64), nullable=False),
    Column("detail", String(4000), nullable=False, default=""),
)

rfps = Table(
    "rfps",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("end_to_end_id", String(35), nullable=False, unique=True),
    Column("amount_minor", Integer, nullable=False),
    Column("creditor_name", String(140), nullable=False),
    Column("creditor_account", String(34), nullable=False),
    Column("creditor_routing", String(9), nullable=False),
    Column("debtor_name", String(140), nullable=False),
    Column("debtor_account", String(34), nullable=False),
    Column("remittance_json", Text, nullable=False, default="[]"),
    Column("expires_on", String(10), nullable=True),  # the last day it is valid
    # "in" at the payer's bank, "out" at the requester's, "internal" if that is the same.
    Column("direction", String(8), nullable=False),
    # At the payer's bank: PENDING, ACCP or RJCT, PAYING, PAID. An unpaid one can end
    # as EXPIRED. At the requester's bank: SENT, ACCP or RJCT, PAID or EXPIRED.
    Column("status", String(16), nullable=False),
    Column("decided_at", String(40), nullable=True),  # when the payer answered
    # At the payer's bank: whether the switch passed the answer on to the requester's bank.
    Column("answer_sent", Boolean, nullable=True),
)

# Well-known internal account ids. They are not customer deposit accounts.
SETTLEMENT = "settlement"
SUSPENSE = "suspense"
HOUSE = "house"
