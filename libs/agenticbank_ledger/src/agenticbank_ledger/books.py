"""Double-entry bank books on SQLAlchemy (SPEC §5.1).

Every ``post`` is rejected unless the legs sum to zero (debits negative,
credits positive). The settlement account is an asset: its position is
debits minus credits, and that figure is what the switch settlement ledger
must equal. Customer and house balances are liabilities (credits minus debits).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Select, Table, case, create_engine, delete, func, insert, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.elements import ColumnElement

from .balance import Direction, Posting, is_balanced
from .errors import ApprovalClosedError, LedgerError
from .schema import (
    HOUSE,
    SETTLEMENT,
    SUSPENSE,
    accounts,
    audit_outbox,
    cases,
    consents,
    customers,
    devices,
    documents,
    held_payments,
    hitl_requests,
    kb_docs,
    ledger_entries,
    metadata,
    parked_recalls,
    payees,
    payments,
    rfps,
    sessions,
    transactions,
)

__all__ = ["HOUSE", "SETTLEMENT", "SUSPENSE", "BankBooks"]

Leg = tuple[str, Direction, int]

# How long a connection waits for another writer before "database is locked".
_BUSY_TIMEOUT_S = 30


# A payment record and its remittance lines.
type HeldPayment = tuple[Mapping[str, Any], tuple[str, ...]]


def storable(text: str) -> bool:
    """False for half of a surrogate pair, which JSON can carry but UTF-8 cannot."""
    return as_storable(text) == text


def as_storable(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


# Neither for the customer's approval ("STEP") nor for a confirmation after a warning ("NAME").
_WAITS_FOR_STAFF = func.coalesce(payments.c.reason_code, "").not_in(("STEP", "NAME"))


class BankBooks:
    """One bank's books, stored in a single SQLite file (or any SQLAlchemy URL)."""

    def __init__(self, db_path: Path, routing: str) -> None:
        self.db_path = db_path
        self.routing = routing
        self._business_date = ""
        self.engine = self._make_engine()
        self._open = threading.local()  # the connection of this thread's open transaction
        metadata.create_all(self.engine)
        self._ensure_internal()

    def _make_engine(self) -> Engine:
        return create_engine(
            f"sqlite:///{self.db_path}",
            poolclass=NullPool,
            connect_args={"check_same_thread": False, "timeout": _BUSY_TIMEOUT_S},
        )

    def close(self) -> None:
        self.engine.dispose()

    def reopen(self) -> None:
        self.close()
        self.engine = self._make_engine()

    @contextmanager
    def atomic(self) -> Iterator[Connection]:
        """Save everything that this thread writes inside the block, or nothing.

        Every method that writes uses it, so a caller can put several of them in one
        block. It takes the database's write lock at the start, so what is read inside
        stays true until the end. Don't wait for a bank or the switch inside the block.
        """
        current: Connection | None = getattr(self._open, "connection", None)
        if current is not None:
            with current.begin_nested():  # part of the block around it
                yield current
            return
        with self.engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            self._open.connection = conn
            try:
                yield conn
            finally:
                self._open.connection = None

    @contextmanager
    def _read(self) -> Iterator[Connection]:
        """Sees what this thread wrote in an open :meth:`atomic` block."""
        current: Connection | None = getattr(self._open, "connection", None)
        if current is not None:
            yield current
            return
        with self.engine.connect() as conn:
            yield conn

    def _ensure_internal(self) -> None:
        with self.atomic() as conn:
            for account_id, number, kind in (
                (SETTLEMENT, "SETTLEMENT", "SETTLEMENT"),
                (SUSPENSE, "SUSPENSE", "SUSPENSE"),
                (HOUSE, "HOUSE", "HOUSE"),
            ):
                found = conn.execute(
                    select(accounts.c.id).where(accounts.c.id == account_id)
                ).first()
                if found is None:
                    conn.execute(
                        insert(accounts).values(
                            id=account_id,
                            customer_id=None,
                            type=kind,
                            number=number,
                            routing=self.routing,
                            currency="USD",
                            status="OPEN",
                        )
                    )

    def open_day(self, prefund_minor: int, ts: str) -> None:
        """Fund the settlement asset and the house liability for ``prefund_minor``."""
        if self.net_credit(SETTLEMENT) != 0:
            return
        self.post(
            "opening",
            ((SETTLEMENT, "debit", prefund_minor), (HOUSE, "credit", prefund_minor)),
            ts=ts,
        )

    def post(
        self, txn_id: str, legs: Sequence[Leg], *, ts: str, covered_by: str | None = None
    ) -> None:
        """Insert a balanced set of ledger entries. Rejects an unbalanced txn.

        ``covered_by`` names an account whose balance must cover its debits. That
        check and the insert are one write transaction, so two parallel posts
        cannot both spend the same funds.
        """
        postings = [Posting(account_id=a, direction=d, amount_minor=m) for a, d, m in legs]
        if not postings or not is_balanced(postings):
            raise LedgerError(f"transaction {txn_id} is not balanced")
        for account_id, _direction, amount in legs:
            if amount < 0:
                raise LedgerError("amounts must be non-negative")
            if self._account(account_id) is None:
                raise LedgerError(f"unknown account {account_id}")
        with self.atomic() as conn:
            if covered_by is not None:
                needed = sum(m for a, d, m in legs if a == covered_by and d == "debit")
                _require_covered(conn, covered_by, needed)
            _insert_entries(conn, txn_id, legs, ts)

    def net_credit(self, account_id: str) -> int:
        """Credits minus debits. Positive for a liability (customer, house, suspense)."""
        debits, credits = self._sums(account_id)
        return credits - debits

    def settlement_position(self) -> int:
        """Asset position of the settlement GL (debits minus credits)."""
        return -self.net_credit(SETTLEMENT)

    def suspense_balance(self) -> int:
        return self.net_credit(SUSPENSE)

    def reserve_funds(self, account_id: str, amount: int, txn_id: str, ts: str) -> None:
        """Move funds from a customer liability into suspense, if they are available.

        Raises ``LedgerError("insufficient funds")`` and posts nothing otherwise.
        """
        self.post(
            txn_id,
            ((account_id, "debit", amount), (SUSPENSE, "credit", amount)),
            ts=ts,
            covered_by=account_id,
        )

    def release_hold(self, account_id: str, amount: int, txn_id: str, ts: str) -> None:
        self.post(
            txn_id,
            ((SUSPENSE, "debit", amount), (account_id, "credit", amount)),
            ts=ts,
        )

    def settle_hold(self, account_id: str, amount: int, txn_id: str, ts: str) -> None:
        """Clear suspense and reduce the settlement asset (funds have left the bank)."""
        del account_id
        self.post(
            txn_id,
            ((SUSPENSE, "debit", amount), (SETTLEMENT, "credit", amount)),
            ts=ts,
        )

    def receive(self, account_id: str, amount: int, txn_id: str, ts: str) -> None:
        """Increase the settlement asset and the customer liability (funds arrived)."""
        self.post(
            txn_id,
            ((SETTLEMENT, "debit", amount), (account_id, "credit", amount)),
            ts=ts,
        )

    def transfer(self, src: str, dst: str, amount: int, txn_id: str, ts: str) -> None:
        """Move a liability balance from ``src`` to ``dst`` (house or customer).

        Does not check the balance of ``src``. See :meth:`book_transfer`.
        """
        self.post(txn_id, ((src, "debit", amount), (dst, "credit", amount)), ts=ts)

    def book_transfer(
        self,
        row: dict[str, Any],
        dst: str,
        credit_id: str,
        payer_name: str,
        text: str,
        ts: str,
        events: Sequence[tuple[str, str]],
    ) -> None:
        """Move money between two customers of this bank and record it, all or nothing.

        ``row`` is the payment record. Its ``id`` is also the ID of the ledger entries and
        of the payer's transaction; ``credit_id`` is the payee's. ``events`` are the audit
        entries, as action and text. A request to pay that this pays becomes ``PAID``.
        Raises ``LedgerError`` if the payer cannot cover the amount.
        """
        src, txn_id, amount = str(row["debtor_acct"]), str(row["id"]), int(row["amount_minor"])
        lines = [
            {
                "id": line_id,
                "account_id": account_id,
                "amount_minor": amount,
                "direction": direction,
                "description": text or "PAYMENT",
                "counterparty_name": counterparty,
                "remittance_info": text,
                "iso_msg_id": None,
                "status": "BOOK",
            }
            for line_id, account_id, direction, counterparty in (
                (txn_id, src, "debit", str(row["creditor_name"])),
                (credit_id, dst, "credit", payer_name),
            )
        ]
        with self.atomic() as conn:
            _require_covered(conn, src, amount)
            _insert_entries(conn, txn_id, ((src, "debit", amount), (dst, "credit", amount)), ts)
            conn.execute(insert(transactions), lines)
            _save_payment(conn, row)
            conn.execute(delete(held_payments).where(held_payments.c.payment_id == txn_id))
            conn.execute(
                update(rfps)
                .where(rfps.c.end_to_end_id == row["rfp_id"], rfps.c.status == "PAYING")
                .values(status="PAID")
            )
            for action, detail in events:
                conn.execute(
                    insert(audit_outbox).values(ts=ts, action=action, detail=detail[:4000])
                )

    def rows(self, table: Table) -> list[Mapping[str, Any]]:
        """Every row of ``table`` in the order of its primary key."""
        with self._read() as conn:
            found = conn.execute(select(table).order_by(*table.primary_key)).mappings().all()
        return [dict(row) for row in found]

    def suspended(self, *txn_ids: str) -> int:
        """What these transactions together leave in suspense."""
        with self._read() as conn:
            debits, credits = _account_sums(conn, SUSPENSE, ledger_entries.c.txn_id.in_(txn_ids))
        return credits - debits

    def return_holds(self) -> list[str]:
        """The UETRs of payments whose return ever had a hold (``RH``) here."""
        query = (
            select(ledger_entries.c.txn_id)
            .where(ledger_entries.c.account_id == SUSPENSE, ledger_entries.c.txn_id.like("RH%"))
            .distinct()
        )
        with self._read() as conn:
            return [str(row[0]).removeprefix("RH") for row in conn.execute(query)]

    def add_customer(
        self, customer_id: str, name: str, email: str, phone: str, risk_tier: str, notes: str
    ) -> None:
        with self.atomic() as conn:
            conn.execute(
                insert(customers).values(
                    id=customer_id,
                    name=name,
                    email=email,
                    phone=phone,
                    risk_tier=risk_tier,
                    notes=notes,
                )
            )

    def add_device(self, customer_id: str, secret: str) -> None:
        with self.atomic() as conn:
            conn.execute(insert(devices).values(customer_id=customer_id, secret=secret))

    def device_secret(self, customer_id: str) -> str | None:
        if not storable(customer_id):
            return None
        with self._read() as conn:
            row = conn.execute(
                select(devices.c.secret).where(devices.c.customer_id == customer_id)
            ).first()
        return str(row[0]) if row is not None else None

    def add_session(self, row: dict[str, Any]) -> bool:
        """Store a session. ``False`` if its nonce was used before."""
        with self.atomic() as conn:
            if row["nonce"] is not None and self._exists(
                select(sessions.c.id).where(sessions.c.nonce == row["nonce"])
            ):
                return False
            conn.execute(insert(sessions).values(**row))
        return True

    def session_by_token(self, token_hash: str) -> Mapping[str, Any] | None:
        query = select(sessions).where(sessions.c.token_hash == token_hash)
        with self._read() as conn:
            row = conn.execute(query).mappings().first()
        return dict(row) if row is not None else None

    def add_account(
        self, account_id: str, customer_id: str, kind: str, number: str, status: str = "OPEN"
    ) -> None:
        with self.atomic() as conn:
            conn.execute(
                insert(accounts).values(
                    id=account_id,
                    customer_id=customer_id,
                    type=kind,
                    number=number,
                    routing=self.routing,
                    currency="USD",
                    status=status,
                )
            )

    def set_account_status(self, account_id: str, status: str) -> None:
        with self.atomic() as conn:
            conn.execute(update(accounts).where(accounts.c.id == account_id).values(status=status))

    def account_by_number(self, number: str) -> Mapping[str, Any] | None:
        with self._read() as conn:
            row = (
                conn.execute(select(accounts).where(accounts.c.number == number)).mappings().first()
            )
        return dict(row) if row is not None else None

    def account(self, account_id: str) -> Mapping[str, Any] | None:
        return self._account(account_id)

    def accounts_of(self, customer_id: str) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = (
                conn.execute(select(accounts).where(accounts.c.customer_id == customer_id))
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def customers(self) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(select(customers).order_by(customers.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def all_accounts(self) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(select(accounts).order_by(accounts.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def add_transaction(
        self,
        txn_id: str,
        account_id: str,
        amount_minor: int,
        direction: str,
        description: str,
        counterparty_name: str,
        remittance_info: str,
        iso_msg_id: str | None,
        status: str = "BOOK",
    ) -> None:
        with self.atomic() as conn:
            conn.execute(
                insert(transactions).values(
                    id=txn_id,
                    account_id=account_id,
                    amount_minor=amount_minor,
                    direction=direction,
                    description=description,
                    counterparty_name=counterparty_name,
                    remittance_info=remittance_info,
                    iso_msg_id=iso_msg_id,
                    status=status,
                )
            )

    def list_transactions(self, account_id: str) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = (
                conn.execute(select(transactions).where(transactions.c.account_id == account_id))
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def add_payment(self, row: dict[str, Any]) -> None:
        with self.atomic() as conn:
            conn.execute(insert(payments).values(**row))

    def save_payment(self, row: dict[str, Any]) -> None:
        """Insert a payment record, or overwrite the one with the same ``id``."""
        with self.atomic() as conn:
            _save_payment(conn, row)

    def keep_held_terms(
        self, payment_id: str, remittance: tuple[str, ...], confirm_by: str | None = None
    ) -> None:
        """Store what the release of a held payment needs besides its record."""
        with self.atomic() as conn:
            conn.execute(
                insert(held_payments).values(
                    payment_id=payment_id,
                    remittance_json=json.dumps(remittance),
                    confirm_by=confirm_by,
                )
            )

    def drop_held_terms(self, payment_id: str) -> None:
        with self.atomic() as conn:
            conn.execute(delete(held_payments).where(held_payments.c.payment_id == payment_id))

    def interrupted_payments(self) -> list[HeldPayment]:
        """Outbound payments without a final status that wait for nobody's decision.

        A payment that is being processed right now looks the same.
        """
        query = (
            select(payments, held_payments.c.remittance_json)
            .outerjoin(held_payments, held_payments.c.payment_id == payments.c.id)
            .where(
                payments.c.direction.in_(("out", "internal", "own")),
                payments.c.status.in_(("PENDING", "RELEASED")),
            )
            .order_by(payments.c.id)
        )
        with self._read() as conn:
            rows = conn.execute(query).mappings().all()
        return [
            (dict(row), tuple(str(line) for line in json.loads(row["remittance_json"] or "[]")))
            for row in rows
        ]

    def payment_of_approval(self, approval_id: str) -> str:
        """The payment ID of an approval request, or an empty string."""
        query = select(hitl_requests.c.payment_id).where(hitl_requests.c.id == approval_id)
        with self._read() as conn:
            row = conn.execute(query).first()
        return str(row[0]) if row is not None else ""

    def is_posted(self, txn_id: str) -> bool:
        """Whether the ledger has entries of this transaction."""
        return self._exists(select(ledger_entries.c.id).where(ledger_entries.c.txn_id == txn_id))

    def has_transaction(self, txn_id: str) -> bool:
        return self._exists(select(transactions.c.id).where(transactions.c.id == txn_id))

    def has_document(self, doc_id: str) -> bool:
        return self._exists(select(documents.c.id).where(documents.c.id == doc_id))

    def _exists(self, query: Select[Any]) -> bool:
        with self._read() as conn:
            return conn.execute(query.limit(1)).first() is not None

    def take_held_payment(self, payment_id: str) -> HeldPayment | None:
        """Mark a payment that is held for ops ``RELEASED`` and return its terms.

        Only one caller gets it. ``None`` means the payment is not held for ops.
        """
        with self.atomic() as conn:
            return _take_held(conn, payment_id, _WAITS_FOR_STAFF)

    def take_unconfirmed(self, payment_id: str) -> HeldPayment | None:
        """Like ``take_held_payment``, for a payment that waits for a confirmation."""
        with self.atomic() as conn:
            return _take_held(conn, payment_id, payments.c.reason_code == "NAME")

    def unconfirmed(self) -> list[tuple[str, HeldPayment]]:
        """The payments that wait for a confirmation after a warning, each with its deadline."""
        query = (
            select(payments, held_payments.c.remittance_json, held_payments.c.confirm_by)
            .join(held_payments, held_payments.c.payment_id == payments.c.id)
            .where(payments.c.status == "HELD", payments.c.reason_code == "NAME")
            .order_by(payments.c.id)
        )
        with self._read() as conn:
            rows = conn.execute(query).mappings().all()
        return [
            (str(row["confirm_by"]), (dict(row), tuple(json.loads(row["remittance_json"]))))
            for row in rows
        ]

    def park_recall(self, uetr: str, camt056_xml: str) -> None:
        """Keep a camt.056 for an ops decision. A newer one for the same payment replaces it."""
        with self.atomic() as conn:
            conn.execute(delete(parked_recalls).where(parked_recalls.c.uetr == uetr))
            conn.execute(insert(parked_recalls).values(uetr=uetr, camt056_xml=camt056_xml))

    def take_parked_recall(self, uetr: str) -> str | None:
        """Remove and return a parked camt.056. Only one caller gets it."""
        with self.atomic() as conn:
            row = conn.execute(
                select(parked_recalls.c.camt056_xml).where(parked_recalls.c.uetr == uetr)
            ).first()
            conn.execute(delete(parked_recalls).where(parked_recalls.c.uetr == uetr))
        return str(row[0]) if row is not None else None

    def update_payment(self, payment_id: str, **values: object) -> None:
        with self.atomic() as conn:
            conn.execute(update(payments).where(payments.c.id == payment_id).values(**values))

    def payment_by_uetr(self, uetr: str, direction: str | None = None) -> Mapping[str, Any] | None:
        stmt = select(payments).where(payments.c.uetr == uetr)
        if direction is not None:
            stmt = stmt.where(payments.c.direction == direction)
        with self._read() as conn:
            row = conn.execute(stmt).mappings().first()
        return dict(row) if row is not None else None

    def payment_by_idempotency(
        self, key: str, principal: str, client_id: str
    ) -> Mapping[str, Any] | None:
        """The payment this customer made with ``key`` through this PSP client."""
        with self._read() as conn:
            row = (
                conn.execute(
                    select(payments).where(
                        payments.c.idempotency_key == key,
                        payments.c.initiated_by_principal == principal,
                        payments.c.client_id == client_id,
                    )
                )
                .mappings()
                .first()
            )
        return dict(row) if row is not None else None

    def payments_rows(self) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(select(payments).order_by(payments.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def set_business_date(self, day: str) -> None:
        self._business_date = day

    def _today_stamp(self) -> str:
        return self._business_date

    def consent_spent_today(self, consent_id: str) -> int:
        """Like ``outbound_today``, for the payments under one consent."""
        return self._sent_today(payments.c.consent_id == consent_id)

    def outbound_today(self, account_id: str) -> int:
        """Sum of outbound payment amounts that are not rejected, for the daily limit.

        Transfers to other customers of this bank count; between own accounts, not.
        Payments in progress and ops holds count. A payment that waits for step-up approval
        or a confirmation does not. A returned payment counts without the amount that came
        back.
        """
        return self._sent_today(payments.c.debtor_acct == account_id)

    def _sent_today(self, which: ColumnElement[bool]) -> int:
        came_back = (
            select(func.coalesce(func.sum(ledger_entries.c.amount_minor), 0))
            .where(
                ledger_entries.c.txn_id == "RCV" + payments.c.uetr,
                ledger_entries.c.account_id == payments.c.debtor_acct,
                ledger_entries.c.direction == "credit",
            )
            .scalar_subquery()
        )
        counted = case(
            (payments.c.status == "RETURNED", payments.c.amount_minor - came_back),
            else_=payments.c.amount_minor,
        )
        with self._read() as conn:
            rows = conn.execute(
                select(counted).where(
                    which,
                    payments.c.direction.in_(("out", "internal")),
                    payments.c.created_on == self._today_stamp(),
                    payments.c.status.in_(("ACSC", "PENDING", "HELD", "RETURNED")),
                    _WAITS_FOR_STAFF,
                )
            ).all()
        return sum(int(r[0]) for r in rows)

    def has_paid(self, customer_id: str, creditor_account: str, creditor_routing: str) -> bool:
        """Whether a payment from any account of the customer to this account has settled."""
        with self._read() as conn:
            found = conn.execute(
                select(payments.c.id)
                .join(accounts, accounts.c.id == payments.c.debtor_acct)
                .where(
                    accounts.c.customer_id == customer_id,
                    payments.c.direction.in_(("out", "internal")),
                    payments.c.creditor_acct == creditor_account,
                    payments.c.creditor_routing == creditor_routing,
                    payments.c.status == "ACSC",
                )
                .limit(1)
            ).first()
        return found is not None

    def add_payee(self, row: dict[str, Any]) -> None:
        with self.atomic() as conn:
            conn.execute(insert(payees).values(**row))

    def payees_of(self, customer_id: str) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = (
                conn.execute(select(payees).where(payees.c.customer_id == customer_id))
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def add_rfp(self, row: dict[str, Any]) -> None:
        with self.atomic() as conn:
            conn.execute(insert(rfps).values(**row))

    def update_rfp(self, end_to_end_id: str, status: str) -> None:
        with self.atomic() as conn:
            conn.execute(
                update(rfps).where(rfps.c.end_to_end_id == end_to_end_id).values(status=status)
            )

    def move_rfp(self, end_to_end_id: str, old: tuple[str, ...], new: str) -> bool:
        """Change the status if it is one of ``old``. Only one caller succeeds."""
        with self.atomic() as conn:
            changed = conn.execute(
                update(rfps)
                .where(rfps.c.end_to_end_id == end_to_end_id, rfps.c.status.in_(old))
                .values(status=new)
            ).rowcount
        return bool(changed)

    def answer_rfp(self, end_to_end_id: str, answer: str, ts: str, entry: str) -> bool:
        """Store the payer's answer with an audit entry. Only the first answer counts."""
        with self.atomic() as conn:
            changed = conn.execute(
                update(rfps)
                .where(rfps.c.end_to_end_id == end_to_end_id, rfps.c.status == "PENDING")
                .values(status=answer, decided_at=ts)
            ).rowcount
            if changed:
                conn.execute(
                    insert(audit_outbox).values(ts=ts, action=f"rfp.{answer}", detail=entry)
                )
        return bool(changed)

    def rfp_answer_sent(self, end_to_end_id: str) -> None:
        """Remember that the requester's bank has the answer, so it is not sent again."""
        with self.atomic() as conn:
            conn.execute(
                update(rfps).where(rfps.c.end_to_end_id == end_to_end_id).values(answer_sent=True)
            )

    def settle_sent_rfp(self, end_to_end_id: str, account_number: str, amount: int) -> None:
        """Mark a request this bank sent as ``PAID``, if the payment has its payee and amount.

        One that has just expired here was paid in time: the payer's bank checks that.
        """
        with self.atomic() as conn:
            conn.execute(
                update(rfps)
                .where(
                    rfps.c.end_to_end_id == end_to_end_id,
                    rfps.c.direction == "out",
                    rfps.c.creditor_account == account_number,
                    rfps.c.amount_minor == amount,
                    rfps.c.status.in_(("SENT", "ACCP", "EXPIRED")),
                )
                .values(status="PAID")
            )

    def has_live_payment(self, rfp_id: str) -> bool:
        """Whether a payment of this request exists that was not rejected."""
        query = select(payments.c.id).where(
            payments.c.rfp_id == rfp_id, payments.c.status != "RJCT"
        )
        with self._read() as conn:
            return conn.execute(query.limit(1)).first() is not None

    def expire_rfps(self, today: str) -> None:
        """Close unpaid requests whose last day is over. One being paid is left alone."""
        with self.atomic() as conn:
            conn.execute(
                update(rfps)
                .where(rfps.c.expires_on < today, rfps.c.status.in_(("SENT", "PENDING", "ACCP")))
                .values(status="EXPIRED")
            )

    def rfp_rows(self, status: str | None = None) -> list[Mapping[str, Any]]:
        stmt = select(rfps)
        if status is not None:
            stmt = stmt.where(rfps.c.status == status)
        with self._read() as conn:
            rows = conn.execute(stmt.order_by(rfps.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def add_document(
        self, doc_id: str, name: str, body: str, customer_id: str | None = None, hidden: str = ""
    ) -> None:
        with self.atomic() as conn:
            conn.execute(
                insert(documents).values(
                    id=doc_id, customer_id=customer_id, name=name, body=body, hidden=hidden
                )
            )

    def documents_named(self, name: str) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(select(documents).where(documents.c.name == name)).mappings().all()
        return [dict(r) for r in rows]

    def add_kb(self, doc_id: str, title: str, body: str) -> None:
        with self.atomic() as conn:
            conn.execute(insert(kb_docs).values(id=doc_id, title=title, body=body))

    def kb_all(self) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(select(kb_docs).order_by(kb_docs.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def add_consent(self, row: dict[str, Any]) -> None:
        with self.atomic() as conn:
            conn.execute(insert(consents).values(**row))
            _audit_consent(conn, str(row["id"]), str(row["status"]), str(row["created_at"]))

    def consents_rows(self) -> list[Mapping[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(select(consents).order_by(consents.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def consent(self, consent_id: str) -> Mapping[str, Any] | None:
        if not storable(consent_id):
            return None
        with self._read() as conn:
            row = (
                conn.execute(select(consents).where(consents.c.id == consent_id)).mappings().first()
            )
        return dict(row) if row is not None else None

    def update_consent(self, consent_id: str, **values: object) -> None:
        with self.atomic() as conn:
            conn.execute(update(consents).where(consents.c.id == consent_id).values(**values))

    def set_consent_status(self, consent_id: str, status: str, ts: str, **values: object) -> None:
        """Change the status and add an audit entry, in one step."""
        with self.atomic() as conn:
            conn.execute(
                update(consents).where(consents.c.id == consent_id).values(status=status, **values)
            )
            _audit_consent(conn, consent_id, status, ts)

    def add_case(self, case_id: str, status: str, summary: str) -> None:
        with self.atomic() as conn:
            conn.execute(insert(cases).values(id=case_id, status=status, summary=summary))

    def update_case(self, case_id: str, status: str) -> None:
        with self.atomic() as conn:
            conn.execute(update(cases).where(cases.c.id == case_id).values(status=status))

    def add_approval(
        self,
        approval_id: str,
        customer_id: str,
        payment_id: str,
        created_at: str,
        expires_at: str,
        terms_json: str,
    ) -> None:
        """Ask ``customer_id`` to approve a held payment."""
        with self.atomic() as conn:
            conn.execute(
                insert(hitl_requests).values(
                    id=approval_id,
                    customer_id=customer_id,
                    payment_id=payment_id,
                    status="OPEN",
                    created_at=created_at,
                    expires_at=expires_at,
                    terms_json=terms_json,
                )
            )

    def open_approvals(self) -> list[tuple[Mapping[str, Any], HeldPayment]]:
        """Every open approval request, oldest first, with the payment it is about."""
        with self._read() as conn:
            requests = (
                conn.execute(
                    select(hitl_requests)
                    .where(hitl_requests.c.status == "OPEN")
                    .order_by(hitl_requests.c.created_at, hitl_requests.c.id)
                )
                .mappings()
                .all()
            )
            found = [(dict(row), _held(conn, str(row["payment_id"]))) for row in requests]
        return [(request, held) for request, held in found if held is not None]

    def decide_approval(
        self,
        approval_id: str,
        customer_id: str,
        status: str,
        decided_at: str,
        code: str | None = None,
    ) -> HeldPayment:
        """Close an open request and take its payment, in one step.

        Only one caller gets the payment. Raises ``LedgerError`` if the customer has no
        such request and ``ApprovalClosedError`` if it is no longer open.
        """
        with self.atomic() as conn:
            which = hitl_requests.c.id == approval_id
            request = conn.execute(select(hitl_requests).where(which)).mappings().first()
            if request is None or str(request["customer_id"]) != customer_id:
                raise LedgerError("unknown approval request")
            if request["status"] != "OPEN":
                raise ApprovalClosedError(f"the approval request is {request['status'].lower()}")
            conn.execute(
                update(hitl_requests)
                .where(which)
                .values(status=status, decided_at=decided_at, code=code)
            )
            held = _take_held(conn, str(request["payment_id"]), payments.c.reason_code == "STEP")
            if held is None:
                raise LedgerError("the payment of this approval request is not held")
        return held

    def audit(self, ts: str, action: str, detail: str) -> None:
        with self.atomic() as conn:
            conn.execute(insert(audit_outbox).values(ts=ts, action=action, detail=detail[:4000]))

    def _account(self, account_id: str) -> Mapping[str, Any] | None:
        if not storable(account_id):
            return None
        with self._read() as conn:
            row = (
                conn.execute(select(accounts).where(accounts.c.id == account_id)).mappings().first()
            )
        return dict(row) if row is not None else None

    def _sums(self, account_id: str) -> tuple[int, int]:
        with self._read() as conn:
            return _account_sums(conn, account_id)


def _audit_consent(conn: Connection, consent_id: str, status: str, ts: str) -> None:
    detail = json.dumps({"consent_id": consent_id, "status": status}, sort_keys=True)
    conn.execute(insert(audit_outbox).values(ts=ts, action=f"consent.{status}", detail=detail))


def _held(
    conn: Connection, payment_id: str, *conditions: ColumnElement[bool]
) -> HeldPayment | None:
    """The record and remittance of a ``HELD`` payment."""
    row = (
        conn.execute(
            select(payments, held_payments.c.remittance_json)
            .join(held_payments, held_payments.c.payment_id == payments.c.id)
            .where(payments.c.id == payment_id, payments.c.status == "HELD", *conditions)
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return dict(row), tuple(str(line) for line in json.loads(row["remittance_json"]))


def _take_held(
    conn: Connection, payment_id: str, condition: ColumnElement[bool]
) -> HeldPayment | None:
    """Like :func:`_held`, and mark it ``RELEASED``. ``conn`` must hold the write lock."""
    held = _held(conn, payment_id, condition)
    if held is not None:
        conn.execute(delete(held_payments).where(held_payments.c.payment_id == payment_id))
        conn.execute(update(payments).where(payments.c.id == payment_id).values(status="RELEASED"))
    return held


def _require_covered(conn: Connection, account_id: str, amount: int) -> None:
    """``conn`` must hold the write lock."""
    debits, credits = _account_sums(conn, account_id)
    if credits - debits < amount:
        raise LedgerError("insufficient funds")


def _insert_entries(conn: Connection, txn_id: str, legs: Sequence[Leg], ts: str) -> None:
    conn.execute(
        insert(ledger_entries),
        [
            {
                "txn_id": txn_id,
                "account_id": account_id,
                "direction": direction,
                "amount_minor": amount,
                "ts": ts,
            }
            for account_id, direction, amount in legs
        ],
    )


def _save_payment(conn: Connection, row: dict[str, Any]) -> None:
    changed = conn.execute(
        update(payments).where(payments.c.id == row["id"]).values(**row)
    ).rowcount
    if not changed:
        conn.execute(insert(payments).values(**row))


def _account_sums(
    conn: Connection, account_id: str, *conditions: ColumnElement[bool]
) -> tuple[int, int]:
    """Total debits and credits of one account, read on ``conn``."""
    debit_sum = func.coalesce(
        func.sum(
            case(
                (ledger_entries.c.direction == "debit", ledger_entries.c.amount_minor),
                else_=0,
            )
        ),
        0,
    )
    credit_sum = func.coalesce(
        func.sum(
            case(
                (ledger_entries.c.direction == "credit", ledger_entries.c.amount_minor),
                else_=0,
            )
        ),
        0,
    )
    stmt = select(debit_sum, credit_sum).where(
        ledger_entries.c.account_id == account_id, *conditions
    )
    return _one(conn, stmt)


def _one(conn: Connection, stmt: Any) -> tuple[int, int]:
    row = conn.execute(stmt).one()
    return int(row[0]), int(row[1])
