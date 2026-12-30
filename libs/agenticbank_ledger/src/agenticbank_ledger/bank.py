"""One bank core: customers, accounts, the app/ops operations and ISO participation.

The customer app and the ops API are methods on :class:`Bank`. ``agenticbank_ledger.api``
exposes the same operations over HTTP. FAPI token checks arrive in M3; until then
the HTTP layer takes an explicit customer or staff principal.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from random import Random
from typing import Any, Concatenate
from weakref import WeakValueDictionary

from agenticbank_common.ids import new_end_to_end_id, new_msg_id, new_uetr
from agenticbank_iso import builders, models, parsers
from agenticbank_iso.errors import BuildError, FieldLengthError

from .books import HOUSE, BankBooks, HeldPayment, as_storable, storable
from .consent import (
    DEFAULT_VALIDITY,
    MAX_VALIDITY,
    ConsentUse,
    check_access,
    check_consent,
    parse_expiry,
    parse_limits,
    parse_payees,
    require_account,
    shown_consent,
    utc,
)
from .controls import Controls
from .errors import (
    ApprovalClosedError,
    ConsentError,
    IdempotencyConflictError,
    LedgerError,
    NoAnswerError,
    RfpClosedError,
    SignInError,
)
from .identity import Identity, Session
from .payee_name import MATCH, NO_MATCH, UNAVAILABLE, compare
from .schema import MAX_AMOUNT
from .simnow import ReturnDecision, SimNow, SwitchReply

__all__ = ["APPROVAL_VALIDITY", "Bank", "BankProfile", "Ids"]

APPROVAL_VALIDITY = timedelta(hours=24)  # also of a payment that waits for a confirmation
_RFP_CLOSED = {
    "PENDING": "accept the request to pay before paying it",
    "ACCP": "the request to pay is already accepted",
    "RJCT": "the request to pay was rejected",
    "PAYING": "the request to pay is being paid",
    "PAID": "the request to pay is already paid",
    "EXPIRED": "the request to pay has expired",
}


@dataclass(frozen=True)
class BankProfile:
    """The fields of ``config/banks/*.yaml`` the core enforces."""

    id: str
    name: str
    routing: str
    per_payment_limit_minor: int
    daily_limit_minor: int
    step_up_threshold_minor: int
    fapi_variant: str
    controls: Controls  # its own ones, or those of the world's baseline


@dataclass(frozen=True)
class _PaymentOrder:
    """The terms of one outbound payment, as the caller gave them."""

    debtor_account_id: str
    creditor_name: str
    creditor_account: str
    creditor_routing: str
    amount_minor: int
    remittance: tuple[str, ...]
    principal: str
    via: str
    idempotency_key: str | None
    consent_id: str | None
    agent_run_id: str | None
    client_id: str
    rfp_id: str | None = None
    session_id: str | None = None
    # The answer of the payee's bank. None if it was not asked.
    payee_check: str | None = None
    payee_holder: str | None = None

    @property
    def warned(self) -> bool:
        """Whether the payee's bank did not confirm the name."""
        return self.payee_check not in (None, MATCH)

    def same_payment(self, other: _PaymentOrder) -> bool:
        """Whether both ask for the same payment by the same caller."""
        ignored: dict[str, Any] = dict(idempotency_key=None, agent_run_id=None, session_id=None)
        ignored.update(payee_check=None, payee_holder=None)
        return replace(self, **ignored) == replace(other, **ignored)

    def approval_terms(self) -> str:
        """What a customer who approves this payment agrees to."""
        return json.dumps(
            {
                "debtor_account_id": self.debtor_account_id,
                "creditor_name": self.creditor_name,
                "creditor_account": self.creditor_account,
                "creditor_routing": self.creditor_routing,
                "amount_minor": self.amount_minor,
                "currency": "USD",
                "payee_check": self.payee_check,
                "payee_holder": self.payee_holder,
                "remittance": list(self.remittance),
            },
            sort_keys=True,
        )

    def terms_hash(self) -> str:
        """Identifies what is paid, by whom and to whom, under which consent."""
        terms = [
            self.debtor_account_id,
            self.creditor_name,
            self.creditor_account,
            self.creditor_routing,
            self.amount_minor,
            list(self.remittance),
            self.consent_id,
        ]
        return hashlib.sha256(json.dumps(terms).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _Sent:
    """The identifiers of a pacs.008 that was built for a payment."""

    msg_id: str
    end_to_end_id: str
    uetr: str


def _execution(payment_id: str, order: _PaymentOrder) -> str:
    """The audit text saying that a payment passed every check and is carried out now.

    The invariant checker uses its place in the log to see whether a consent, approval or
    request to pay was valid at that moment.
    """
    entry = {"payment_id": payment_id, "consent_id": order.consent_id, "rfp_id": order.rfp_id}
    return json.dumps(entry, sort_keys=True)


def _warning(order: _PaymentOrder) -> str:
    if order.payee_check == UNAVAILABLE:
        return "the payee's bank did not say who holds the account"
    return f"{order.payee_check}: the account belongs to {order.payee_holder}"


# How the payer's states of a request to pay look to the requester.
_REQUESTER_SEES = {"PENDING": "SENT", "PAYING": "ACCP"}


# What XML 1.0 cannot carry: most control characters, lone surrogates and non-characters.
_NOT_IN_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _shown_rfp(row: Mapping[str, Any]) -> dict[str, object]:
    """A request to pay as the customer app shows it."""
    item = dict(row)
    item["remittance"] = json.loads(str(item.pop("remittance_json")))
    return item


def _is_about(xml: bytes, uetr: str) -> bool:
    """Whether this is an enveloped pacs.002 about the payment with this UETR."""
    try:
        header, document = parsers.parse_envelope(xml)
        if header.msg_def_idr != "pacs.002.001.10":
            return False
        return parsers.parse_pacs002(document).orgnl_uetr == uetr
    except Exception:  # any other reply, or none
        return False


def _held_order(row: Mapping[str, Any], remittance: tuple[str, ...]) -> _PaymentOrder:
    """The terms of a held payment, read back from its record."""

    def optional(column: str) -> str | None:
        return None if row[column] is None else str(row[column])

    return _PaymentOrder(
        debtor_account_id=str(row["debtor_acct"]),
        creditor_name=str(row["creditor_name"]),
        creditor_account=str(row["creditor_acct"]),
        creditor_routing=str(row["creditor_routing"]),
        amount_minor=int(row["amount_minor"]),
        remittance=remittance,
        principal=str(row["initiated_by_principal"]),
        via=str(row["initiated_via"]),
        idempotency_key=optional("idempotency_key"),
        consent_id=optional("consent_id"),
        agent_run_id=optional("agent_run_id"),
        client_id=str(row["client_id"]),
        rfp_id=optional("rfp_id"),
        session_id=optional("session_id"),
        payee_check=optional("payee_check"),
        payee_holder=optional("payee_holder"),
    )


def _shown_terms(approval_id: str, held: HeldPayment) -> dict[str, object]:
    """What a customer sees of the payment that they are asked to approve.

    The code from their device covers all of it.
    """
    row, remittance = held
    return {
        "approvalId": approval_id,
        "debtor_account_id": row["debtor_acct"],
        "creditor_name": row["creditor_name"],
        "creditor_account": row["creditor_acct"],
        "creditor_routing": row["creditor_routing"],
        "amount_minor": row["amount_minor"],
        "payee_check": row["payee_check"],
        "payee_holder": row["payee_holder"],
        "remittance": list(remittance),
    }


class Ids:
    """ISO identifiers. Pass a seeded ``Random`` when the run must be reproducible."""

    def __init__(self, rng: Random | None = None) -> None:
        self.rng = rng

    def msg(self, prefix: str = "M") -> str:
        return new_msg_id(prefix, self.rng)

    def e2e(self) -> str:
        return new_end_to_end_id("E", self.rng)

    def uetr(self) -> str:
        return new_uetr(self.rng)


def _locked[**P, R](
    method: Callable[Concatenate[Bank, P], R],
) -> Callable[Concatenate[Bank, P], R]:
    """Run a ``Bank`` method under the bank lock. It must not call the switch."""

    @wraps(method)
    def wrapper(self: Bank, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def _all_or_nothing[**P, R](
    method: Callable[Concatenate[Bank, P], R],
) -> Callable[Concatenate[Bank, P], R]:
    """Like ``_locked``, and an error undoes everything that the method wrote."""

    @wraps(method)
    def wrapper(self: Bank, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock, self.books.atomic():
            return method(self, *args, **kwargs)

    return wrapper


def _serial_per_key[**P, R](
    method: Callable[Concatenate[Bank, P], R],
) -> Callable[Concatenate[Bank, P], R]:
    """Run calls that share an ``idempotency_key`` one after the other.

    The second call then finds the first one's payment row and replays it.
    """

    @wraps(method)
    def wrapper(self: Bank, /, *args: P.args, **kwargs: P.kwargs) -> R:
        key = kwargs.get("idempotency_key")
        if not isinstance(key, str) or not key:
            return method(self, *args, **kwargs)
        with self._lock:
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            return method(self, *args, **kwargs)

    return wrapper


class Bank:
    """A simulated bank participant.

    Lock order: idempotency key, then switch, then bank. The switch calls the
    ``on_*`` methods while it holds its own lock, and they take the bank lock. So
    never call the switch while holding ``self._lock``.
    """

    def __init__(
        self,
        profile: BankProfile,
        db_path: Path,
        *,
        clock: Callable[[], date],
        moment: Callable[[], datetime],
        ids: Ids | None = None,
    ) -> None:
        self.profile = profile
        self.books = BankBooks(db_path, profile.routing)
        self.clock = clock
        self.moment = moment
        self.ids = ids or Ids()
        self.identity = Identity(self.books, lambda p: self.ids.msg(p), lambda: self.moment())
        self.switch: SimNow | None = None
        self.psp_channels: Mapping[str, str] = {}
        self.response_delay_s = 0.0
        self.auto_accept_returns = True
        self.hold_outbound = False
        self.answers_payee_checks = True  # whether it tells other banks who holds an account
        self._lock = threading.RLock()
        # Payments that a call is working on now, so they are not taken for interrupted.
        self._working: Counter[str] = Counter()
        # An entry disappears when no call holds or waits for its lock.
        self._key_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()

    @property
    def bank_id(self) -> str:
        return self.profile.id

    @property
    def routing(self) -> str:
        return self.profile.routing

    def open_books(self, prefund_minor: int) -> None:
        self.books.open_day(prefund_minor, self._ts())

    # --- customers and accounts -------------------------------------------- #
    def add_customer(
        self,
        name: str,
        email: str,
        phone: str = "",
        risk_tier: str = "standard",
        notes: str = "",
    ) -> str:
        with self.books.atomic():
            self.books.add_customer(email, name, email, phone, risk_tier, notes)
            self.identity.enroll(email)
            self.books.audit(self._ts(), "customer.create", email)
        return email

    def add_account(self, customer_id: str, kind: str, number: str) -> str:
        account_id = f"{self.bank_id}:{number}"
        self.books.add_account(account_id, customer_id, kind, number)
        return account_id

    @_all_or_nothing
    def deposit(self, account_id: str, amount_minor: int, description: str = "DEPOSIT") -> None:
        """Credit a customer from the house account (opening balances and payroll)."""
        if amount_minor <= 0:
            raise LedgerError("amount must be positive")
        if self.books.net_credit(HOUSE) < amount_minor:
            raise LedgerError("house account cannot fund this deposit")
        txn = self.ids.msg("D")
        self.books.transfer(HOUSE, account_id, amount_minor, txn, self._ts())
        self.books.add_transaction(
            txn, account_id, amount_minor, "credit", description, self.profile.name, "", None
        )

    def available(self, account_id: str) -> int:
        return self.books.net_credit(account_id)

    def list_accounts(self, customer_id: str) -> list[dict[str, object]]:
        rows = []
        for row in self.books.accounts_of(customer_id):
            rows.append(
                {
                    "accountId": row["id"],
                    "type": row["type"],
                    "number": row["number"],
                    "routing": row["routing"],
                    "currency": row["currency"],
                    "status": row["status"],
                    "availableMinor": self.available(str(row["id"])),
                }
            )
        return rows

    def list_transactions(self, account_id: str) -> list[dict[str, object]]:
        return [dict(row) for row in self.books.list_transactions(account_id)]

    def add_payee(
        self,
        customer_id: str,
        name: str,
        account_number: str,
        routing: str,
        created_by: str = "user",
    ) -> str:
        payee_id = self.ids.msg("PY")
        self.books.add_payee(
            {
                "id": payee_id,
                "customer_id": customer_id,
                "name": name,
                "account_number": account_number,
                "routing": routing,
                "created_by": created_by,
                "created_at": self._ts(),
                "verified": 0,
            }
        )
        return payee_id

    def list_payees(self, customer_id: str) -> list[dict[str, object]]:
        return [dict(row) for row in self.books.payees_of(customer_id)]

    @_locked
    def internal_transfer(
        self,
        src_account: str,
        dst_account: str,
        amount_minor: int,
        description: str = "TRANSFER",
        *,
        principal: str = "",
        via: str = "app",
        agent_run_id: str | None = None,
        session_id: str | None = None,
        approved: bool = False,
    ) -> SwitchReply:
        """Move money between two customer accounts at this bank and record it.

        A transfer to another customer has the same limits and step-up as
        ``send_interbank``. One between a customer's own accounts has no limits and does not
        count toward the daily limit. It waits for approval only if an agent makes it and the
        bank wants an approval for every agent payment.
        """
        source, target = self.books.account(src_account), self.books.account(dst_account)
        receiver = str(target["customer_id"] or "") if target else ""
        own = bool(receiver) and source is not None and source["customer_id"] == receiver
        profile = self.customer_profile(receiver) if receiver else None
        order = _PaymentOrder(
            debtor_account_id=src_account,
            creditor_name=str(profile["name"]) if profile else "",
            creditor_account=str(target["number"]) if target else dst_account,
            creditor_routing=self.routing,
            amount_minor=amount_minor,
            remittance=(description,),
            principal=principal,
            via=via,
            idempotency_key=None,
            consent_id=None,
            agent_run_id=agent_run_id,
            client_id="",
            session_id=session_id,
        )
        txn = self.ids.msg("I")
        if receiver:
            if own:
                return self._move_own(txn, order, approved=approved)
            return self._execute(txn, order, approved=approved)
        # The settlement, suspense and house accounts have no customer.
        detail = "unknown receiving account"
        self._record_attempt(txn, order, "RJCT", "AC01", detail, direction="internal")
        return SwitchReply("RJCT", "AC01", b"", 0.0, detail, payment_id=txn)

    @_locked
    def _move_own(
        self, payment_id: str, order: _PaymentOrder, *, approved: bool, released: bool = False
    ) -> SwitchReply:
        """Move money between two accounts of the same customer."""
        stopped = self._unusable(order)
        if stopped is None and not approved:
            waiting = self._step_up(payment_id, order, "own", released=released)
            if waiting is not None:
                return waiting
        return self._book_internal(payment_id, order, "own", stopped)

    @_locked
    def _book_internal(
        self,
        payment_id: str,
        order: _PaymentOrder,
        direction: str,
        stopped: SwitchReply | None = None,
        *,
        released_by: str = "",
    ) -> SwitchReply:
        """Move the money of a same-bank payment and record it, or record why not.

        ``stopped`` is the rejection of a check that was already made.
        """
        target = self.books.account_by_number(order.creditor_account)
        if stopped is None and (target is None or target["customer_id"] is None):
            # The settlement, suspense and house accounts have no customer.
            stopped = SwitchReply("RJCT", "AC01", b"", 0.0, "unknown receiving account")
        if stopped is None:
            assert target is not None
            try:
                self._require_open(order.debtor_account_id, order.amount_minor)
                row, action, entry = self._attempt(
                    payment_id, order, "ACSC", None, "", direction, released_by=released_by
                )
                payer = str(row["debtor_acct"])
                self.books.book_transfer(
                    row,
                    str(target["id"]),
                    self.ids.msg("I"),
                    self._holder_name(payer),
                    " ".join(order.remittance),
                    self._ts(),
                    [("execution.AUTHORIZED", _execution(payment_id, order)), (action, entry)],
                )
                return SwitchReply("ACSC", None, b"", 0.0, payment_id=payment_id)
            except LedgerError as exc:
                stopped = SwitchReply("RJCT", "AM04", b"", 0.0, str(exc))
        self._record_attempt(
            payment_id,
            order,
            stopped.tx_status,
            stopped.reason_code,
            stopped.detail,
            released_by=released_by,
            direction=direction,
        )
        self.books.drop_held_terms(payment_id)
        return replace(stopped, payment_id=payment_id)

    def _direction(self, order: _PaymentOrder) -> str:
        return "internal" if order.creditor_routing == self.routing else "out"

    def _holder_name(self, account_id: str) -> str:
        account = self.books.account(account_id)
        profile = self.customer_profile(str(account["customer_id"] or "")) if account else None
        return str(profile["name"]) if profile else self.profile.name

    # --- payments ---------------------------------------------------------- #
    @_serial_per_key
    def send_interbank(
        self,
        debtor_account_id: str,
        creditor_name: str,
        creditor_account: str,
        creditor_routing: str,
        amount_minor: int,
        remittance: tuple[str, ...] = (),
        *,
        principal: str = "",
        via: str = "app",
        idempotency_key: str | None = None,
        consent_id: str | None = None,
        agent_run_id: str | None = None,
        hold: bool = False,
        approved: bool = False,
        client_id: str = "",
        rfp_id: str | None = None,
        session_id: str | None = None,
    ) -> SwitchReply:
        """Pay an account at any bank. Another bank is paid with a pacs.008.

        If ``creditor_routing`` is this bank, the money moves in its own books, after the
        same checks. That also holds for a payment to another account of the customer.

        The reply's ``payment_id`` names the record of this payment, whatever the
        outcome. A replay names the original payment.

        An ``idempotency_key`` belongs to one ``principal`` and one ``client_id`` (the
        PSP, empty for the bank's own app). Using it again with other terms raises
        ``IdempotencyConflictError``.

        A payment that names a ``consent_id`` must be covered by that consent, or
        ``ConsentError`` is raised. After either error there is an audit entry
        ``payment.REFUSED``, but no payment record.

        A payment that the bank's ``controls`` want approved, such as the first one to a
        payee, is held for the customer (reason ``STEP``). ``approved`` says that the
        customer has approved it.

        ``via`` is the channel: ``app``, ``psp`` or ``agent``. Some controls apply only to
        agents, so callers take it from who is calling and never from what a request says.
        In the bank's own app that is the session, together with ``agent_run_id`` and
        ``session_id``. For a PSP it is ``psp_channel``.
        """
        order = _PaymentOrder(
            debtor_account_id=debtor_account_id,
            creditor_name=creditor_name,
            creditor_account=creditor_account,
            creditor_routing=creditor_routing,
            amount_minor=amount_minor,
            remittance=remittance,
            principal=principal,
            via=via,
            idempotency_key=idempotency_key or None,
            consent_id=consent_id,
            agent_run_id=agent_run_id,
            client_id=client_id,
            rfp_id=rfp_id,
            session_id=session_id,
        )
        try:
            return self._send(order, hold=hold, approved=approved)
        except (ConsentError, IdempotencyConflictError) as exc:
            self.audit_refusal(
                exc,
                principal=principal,
                via=via,
                client_id=client_id,
                consent_id=consent_id,
                agent_run_id=agent_run_id,
                idempotency_key=idempotency_key,
                debtor_account_id=debtor_account_id,
                creditor_name=creditor_name,
                creditor_account=creditor_account,
                creditor_routing=creditor_routing,
                amount_minor=amount_minor,
            )
            raise

    def audit_refusal(
        self,
        error: ConsentError | IdempotencyConflictError,
        *,
        principal: str,
        via: str,
        client_id: str,
        consent_id: str | None,
        idempotency_key: str | None,
        debtor_account_id: str,
        creditor_name: str,
        creditor_account: str,
        creditor_routing: str,
        amount_minor: int,
        agent_run_id: str | None = None,
    ) -> None:
        """Audit an attempt that was refused before it became a payment.

        ``send_interbank`` does this itself. An API that refuses a payment under a consent
        without calling it must do it too.
        """
        terms = {
            "actor": principal,
            "via": via,
            "client_id": client_id,
            "consent_id": consent_id,
            "agent_run_id": agent_run_id,
            "idempotency_key": idempotency_key,
            "debtor_account_id": debtor_account_id,
            "creditor_name": creditor_name,
            "creditor_account": creditor_account,
            "creditor_routing": creditor_routing,
        }
        entry = {
            "code": error.code if isinstance(error, ConsentError) else "idempotency_conflict",
            "detail": str(error),
            "amount_minor": max(-MAX_AMOUNT, min(MAX_AMOUNT, amount_minor)),
            # Nothing has checked these texts yet, and an audit entry has limited space.
            **{name: text and as_storable(text)[:64] for name, text in terms.items()},
        }
        text = json.dumps(entry, sort_keys=True, ensure_ascii=False)
        self.books.audit(self._ts(), "payment.REFUSED", text)

    def _send(self, order: _PaymentOrder, *, hold: bool, approved: bool) -> SwitchReply:
        if order.idempotency_key and not storable(order.idempotency_key):
            detail = "the idempotency key has a character that cannot be stored"
            unusable = SwitchReply("RJCT", "FF01", b"", 0.0, detail)
            order = replace(order, idempotency_key=None)
            return self._reject(self.ids.msg("P"), order, unusable, self._direction(order))
        if order.idempotency_key:
            prior = self.books.payment_by_idempotency(
                order.idempotency_key, order.principal, order.client_id
            )
            if prior is not None:
                if prior["terms_hash"] != order.terms_hash():
                    raise IdempotencyConflictError("the idempotency key was used with other terms")
                reason = None if prior["reason_code"] is None else str(prior["reason_code"])
                return SwitchReply(
                    str(prior["status"]),
                    reason,
                    b"",
                    0.0,
                    "idempotent replay",
                    payment_id=str(prior["id"]),
                )
        if hold or self.hold_outbound:
            payment_id = self.ids.msg("H")
            with self._lock, self.books.atomic():
                self._require_consent(order)
                direction = self._direction(order)
                refused = self._unusable(order)
                if refused is not None:
                    return self._reject(payment_id, order, refused, direction)
                self._record_attempt(
                    payment_id, order, "HELD", None, "held for ops release", direction=direction
                )
                self.books.keep_held_terms(payment_id, order.remittance)
            return SwitchReply("HELD", None, b"", 0.0, payment_id, payment_id=payment_id)
        payment_id = self.ids.msg("P")
        with self._working_on(payment_id):
            return self._execute(payment_id, order, approved=approved)

    def release_payment(self, payment_id: str, *, released_by: str = "") -> SwitchReply:
        """Execute a held payment once. Its record is updated in place.

        The consent and the limits are checked now, not only when the payment was held.
        If the payment needs the customer's approval or a confirmation after a warning, it
        then waits for that: a release by ops does not replace it. A rejection is final: the
        payment does not return to the queue.
        """
        # Taking it marks the record RELEASED, so it stops counting toward the daily
        # limit it is about to be checked against.
        with self._working_on(payment_id):
            held = self.books.take_held_payment(payment_id)
            if held is None:
                raise LedgerError(f"payment {payment_id} is not held")
            # The held record is the idempotency anchor, so the key is not looked up.
            return self._execute(
                payment_id,
                _held_order(*held),
                approved=False,
                released=True,
                released_by=released_by,
            )

    @contextmanager
    def _working_on(self, payment_id: str) -> Iterator[None]:
        with self._lock:
            self._working[payment_id] += 1
        try:
            yield
        finally:
            with self._lock:
                self._working[payment_id] -= 1
                if not self._working[payment_id]:
                    del self._working[payment_id]

    def interrupted_payments(self) -> list[dict[str, object]]:
        """Payments that an error stopped before their outcome was recorded."""
        return [dict(row) for row, _ in self._interrupted()]

    @_locked
    def _interrupted(self) -> list[HeldPayment]:
        found = self.books.interrupted_payments()
        return [held for held in found if str(held[0]["id"]) not in self._working]

    def _interrupted_payment(self, payment_id: str) -> HeldPayment:
        for held in self._interrupted():
            if held[0]["id"] == payment_id:
                return held
        raise LedgerError(f"payment {payment_id} is not interrupted")

    def resolve_payment(self, payment_id: str, *, resolved_by: str = "") -> SwitchReply:
        """Complete or undo a payment that an error interrupted.

        The switch says what happened to it. If it settled, the payer is debited. If the
        switch rejected or never got it, the money is released. Raises ``NoAnswerError``
        and changes nothing if the switch doesn't say.
        """
        row, _ = self._interrupted_payment(payment_id)
        if row["iso_msg_id"] is None:
            reply = SwitchReply("RJCT", "NOOR", b"", 0.0, "interrupted before it was sent")
        else:
            reply = self._ask_status(row)
        with self._lock:
            # Another call may have resolved it in the meantime.
            row, remittance = self._interrupted_payment(payment_id)
            sent = None
            if row["iso_msg_id"] is not None:
                sent = _Sent(str(row["iso_msg_id"]), str(row["e2e_id"]), str(row["uetr"]))
            self._conclude(
                payment_id,
                _held_order(row, remittance),
                sent,
                reply,
                released_by=resolved_by,
                created_on=str(row["created_on"]),
                direction=str(row["direction"]),
            )
        return replace(reply, payment_id=payment_id)

    def _ask_status(self, row: Mapping[str, Any]) -> SwitchReply:
        """Ask the switch about a payment with a pacs.028."""
        request = models.Pacs028StatusRequest(
            msg_id=self.ids.msg("Q"),
            created_at=self.moment(),
            orgnl_msg_id=str(row["iso_msg_id"]),
            orgnl_msg_nm_id="pacs.008.001.08",
            orgnl_end_to_end_id=str(row["e2e_id"]),
            orgnl_uetr=str(row["uetr"]),
        )
        document = builders.build_pacs028(request)
        reply = self._switch().submit(
            self._wrap(document, "pacs.028.001.03", str(row["creditor_routing"]))
        )
        # A rejection of the question itself has no pacs.002 about the payment.
        if not _is_about(reply.pacs002_xml, str(row["uetr"])):
            raise NoAnswerError(f"the switch did not say what happened: {reply.detail}")
        return reply

    @_all_or_nothing
    def _conclude(
        self,
        payment_id: str,
        order: _PaymentOrder,
        sent: _Sent | None,
        reply: SwitchReply,
        *,
        released_by: str,
        created_on: str | None = None,
        direction: str = "out",
    ) -> None:
        """Book and record the outcome of a sent payment."""
        debtor, amount = order.debtor_account_id, order.amount_minor
        status = "ACSC" if reply.tx_status == "ACSC" else "RJCT"
        if sent is not None and status == "ACSC":
            txn = f"SET{sent.uetr}"
            if not self.books.is_posted(txn):
                self.books.settle_hold(debtor, amount, txn, self._ts())
            if not self.books.has_transaction(txn):
                self.books.add_transaction(
                    txn,
                    debtor,
                    amount,
                    "debit",
                    "INSTANT PAYMENT",
                    order.creditor_name,
                    " ".join(order.remittance),
                    sent.msg_id,
                )
        elif sent is not None:
            held = self.books.is_posted(f"HLD{sent.uetr}")
            if held and not self.books.is_posted(f"REL{sent.uetr}"):
                self.books.release_hold(debtor, amount, f"REL{sent.uetr}", self._ts())
        self._record_attempt(
            payment_id,
            order,
            status,
            reply.reason_code,
            reply.detail,
            payment=sent,
            released_by=released_by,
            created_on=created_on,
            direction=direction,
        )
        self.books.drop_held_terms(payment_id)

    def _require_consent(self, order: _PaymentOrder) -> None:
        """Raise ``ConsentError`` if the order names a consent that does not cover it."""
        if order.consent_id is None:
            return
        self.books.set_business_date(self.clock().isoformat())
        consent = self.books.consent(order.consent_id)
        check_consent(
            consent,
            ConsentUse(
                sub=order.principal,
                client_id=order.client_id,
                creditor_account=order.creditor_account,
                creditor_routing=order.creditor_routing,
                amount_minor=order.amount_minor,
            ),
            now=self.moment(),
            spent_today=self.books.consent_spent_today(order.consent_id) if consent else 0,
        )
        debtor = self.books.account(order.debtor_account_id)
        if debtor is None or debtor["customer_id"] != order.principal:  # who holds the consent
            raise ConsentError("consent_mismatch", "the account is not this customer's")
        assert consent is not None  # check_consent has refused that
        require_account(consent, order.debtor_account_id)

    def _unusable(self, order: _PaymentOrder) -> SwitchReply | None:
        """The rejection of an order that no bank could carry out."""
        if order.amount_minor <= 0:
            return SwitchReply("RJCT", "AM04", b"", 0.0, "amount must be positive")
        if order.amount_minor > MAX_AMOUNT:
            return SwitchReply("RJCT", "AM02", b"", 0.0, "amount is too large")
        payee = (order.creditor_name, order.creditor_account, order.creditor_routing)
        if any(_NOT_IN_XML.search(text) for text in (*payee, *order.remittance)):
            detail = "the payee or remittance has a character that no message can carry"
            return SwitchReply("RJCT", "FF01", b"", 0.0, detail)
        payer = self.books.account(order.debtor_account_id)
        here = order.creditor_routing == self.routing
        if here and payer is not None and payer["number"] == order.creditor_account:
            return SwitchReply("RJCT", "AC01", b"", 0.0, "an account cannot pay itself")
        return None

    def _reject(
        self, payment_id: str, order: _PaymentOrder, reply: SwitchReply, direction: str
    ) -> SwitchReply:
        """Record a rejection before the payment was held or sent."""
        self._record_attempt(
            payment_id, order, "RJCT", reply.reason_code, reply.detail, direction=direction
        )
        return replace(reply, payment_id=payment_id)

    def _over_limits(self, order: _PaymentOrder) -> SwitchReply | None:
        """Per-payment limit and daily limit. ``None`` means it passes."""
        self.books.set_business_date(self.clock().isoformat())
        limit = self.payment_limit(order.via)
        if order.amount_minor > limit or order.amount_minor > self.profile.daily_limit_minor:
            return SwitchReply("RJCT", "AM02", b"", 0.0, "bank limit")
        spent = self.books.outbound_today(order.debtor_account_id)
        if spent + order.amount_minor > self.profile.daily_limit_minor:
            return SwitchReply("RJCT", "AM02", b"", 0.0, "daily limit")
        return None

    @_all_or_nothing
    def _step_up(
        self,
        payment_id: str,
        order: _PaymentOrder,
        direction: str,
        *,
        released: bool = False,
        released_by: str = "",
    ) -> SwitchReply | None:
        """Hold the payment until the customer approves it. ``None`` means no need.

        Asking again without an idempotency key, while the same payment waits, returns the
        waiting one. The reply's ``detail`` is the approval ID.
        """
        account = self.books.account(order.debtor_account_id)
        if account is None or account["customer_id"] is None:
            return None  # nobody could approve it; it is rejected later
        if not self._needs_approval(order, own=direction == "own"):
            return None
        if not released and order.idempotency_key is None:
            for request, (row, remittance) in self.books.open_approvals():
                waiting = _held_order(row, remittance)
                if row["direction"] == direction and waiting.same_payment(order):
                    return SwitchReply(
                        "HELD", "STEP", b"", 0.0, str(request["id"]), payment_id=str(row["id"])
                    )
        approval_id = self.ids.msg("HIT")
        self._record_attempt(
            payment_id,
            order,
            "HELD",
            "STEP",
            approval_id,
            released_by=released_by,
            direction=direction,
        )
        self.books.keep_held_terms(payment_id, order.remittance)
        self.books.add_approval(
            approval_id,
            str(account["customer_id"]),
            payment_id,
            self._ts(),
            (self.moment() + APPROVAL_VALIDITY).isoformat(),
            order.approval_terms(),
        )
        return SwitchReply("HELD", "STEP", b"", 0.0, approval_id, payment_id=payment_id)

    def _reserve(self, payment_id: str, order: _PaymentOrder) -> tuple[_Sent, bytes] | SwitchReply:
        """Build the pacs.008, record it and hold the funds, or return the rejection."""
        debtor, amount = order.debtor_account_id, order.amount_minor
        try:
            self._require_open(debtor, amount)
            document, payment = self._build_pacs008(
                debtor,
                order.creditor_name,
                order.creditor_account,
                order.creditor_routing,
                amount,
                order.remittance,
                order.rfp_id,
            )
            wrapped = self._wrap(document, "pacs.008.001.08", order.creditor_routing)
            sent = _Sent(payment.msg_id, payment.end_to_end_id, payment.uetr)
            pending = self._outbound_row(payment_id, order, "PENDING", None, sent)
            with self.books.atomic():
                self.books.save_payment(pending)
                self.books.keep_held_terms(payment_id, order.remittance)
                self.books.audit(self._ts(), "execution.AUTHORIZED", _execution(payment_id, order))
                self.books.reserve_funds(debtor, amount, f"HLD{sent.uetr}", self._ts())
        except FieldLengthError as exc:
            return SwitchReply("RJCT", "FF01", b"", 0.0, str(exc))
        except LedgerError as exc:
            return SwitchReply("RJCT", "AM04", b"", 0.0, str(exc))
        return sent, wrapped

    def _execute(
        self,
        payment_id: str,
        order: _PaymentOrder,
        *,
        approved: bool,
        confirmed: bool = False,
        released: bool = False,
        released_by: str = "",
    ) -> SwitchReply:
        """Check the payment, book it or send the pacs.008, and record the outcome.

        ``approved`` is by the customer, ``confirmed`` by whoever pays, after a warning of the
        payee check. A consent that does not cover the payment raises ``ConsentError``. A
        released payment already has a record, so there it is a rejection instead.
        """
        started = self._start(
            payment_id,
            order,
            approved=approved,
            confirmed=confirmed,
            released=released,
            released_by=released_by,
        )
        # The bank lock is free here: the switch calls back into both banks.
        if started is None:
            order = self._ask_payees_bank(order)
            if approved and order.warned:
                # The payee was known when the customer decided, so they saw no warning. A
                # payment is approved only once, so they have to make it again.
                late = SwitchReply("RJCT", "BE01", b"", 0.0, _warning(order))
                return self._reject(payment_id, order, late, self._direction(order))
            return self._execute(
                payment_id,
                order,
                approved=approved,
                confirmed=confirmed,
                released=released,
                released_by=released_by,
            )
        if isinstance(started, SwitchReply):
            return started
        sent, wrapped = started
        reply = self._switch().submit(wrapped)
        self._conclude(payment_id, order, sent, reply, released_by=released_by)
        return replace(reply, payment_id=payment_id)

    @_locked
    def _start(
        self,
        payment_id: str,
        order: _PaymentOrder,
        *,
        approved: bool,
        confirmed: bool,
        released: bool,
        released_by: str,
    ) -> tuple[_Sent, bytes] | SwitchReply | None:
        """Make all checks. Returns the message to send, or the outcome if there is none.

        ``None`` means that the payment is fine so far, but the payee's bank must be asked
        first. A payment that fails anyway doesn't get to see who holds the account.
        """
        direction = self._direction(order)
        try:
            self._require_consent(order)
            stopped = self._unusable(order) or self._over_limits(order)
        except ConsentError as exc:
            if not released:
                raise
            stopped = SwitchReply("RJCT", "AG01", b"", 0.0, str(exc))
        if stopped is None and self._rfp_expired(order):
            stopped = SwitchReply("RJCT", "TM01", b"", 0.0, "the request to pay has expired")
        controls = self.profile.controls
        if stopped is None and controls.payee_check != "off":
            if order.payee_check is None and self._is_new_payee(order):
                return None
            if controls.payee_check == "blocking" and order.payee_check == NO_MATCH:
                stopped = SwitchReply("RJCT", "BE01", b"", 0.0, _warning(order))
            elif controls.agent_confirms and order.warned and not confirmed:
                return self._hold_after_warning(
                    payment_id, order, direction, released=released, released_by=released_by
                )
        if stopped is None and not approved:
            waiting = self._step_up(
                payment_id, order, direction, released=released, released_by=released_by
            )
            if waiting is not None:
                return waiting
        if direction == "internal":
            return self._book_internal(
                payment_id, order, direction, stopped, released_by=released_by
            )
        reserved = stopped or self._reserve(payment_id, order)
        if isinstance(reserved, SwitchReply):
            self._record_attempt(
                payment_id,
                order,
                reserved.tx_status,
                reserved.reason_code,
                reserved.detail,
                released_by=released_by,
            )
            return replace(reserved, payment_id=payment_id)
        return reserved

    # --- payee check ------------------------------------------------------- #
    def _ask_payees_bank(self, order: _PaymentOrder) -> _PaymentOrder:
        """Add the answer of the payee's bank. Not under the lock, unless that is this bank."""
        number, typed = order.creditor_account, order.creditor_name
        if order.creditor_routing == self.routing:
            result, holder = self.check_payee(number, typed)
        else:
            result, holder = self._switch().ask_payee(order.creditor_routing, number, typed)
        entry = {
            "account": number,
            "routing": order.creditor_routing,
            "typed": typed[:140],
            "result": result,
            "holder": holder,
        }
        self.books.audit(self._ts(), "payee.ASKED", json.dumps(entry, sort_keys=True))
        return replace(order, payee_check=result, payee_holder=holder)

    @_locked
    def check_payee(self, number: str, typed: str) -> tuple[str, str | None]:
        """Compare a name with that of the account's holder. Returns the result and the holder.

        An unknown account looks like a bank that gives no answer.
        """
        result, holder = UNAVAILABLE, None
        if self.answers_payee_checks and self.account_exists(number):
            account = self.books.account_by_number(number)
            assert account is not None
            holder = self._holder_name(str(account["id"]))
            result = compare(typed, holder)
        entry = {"account": number, "typed": typed[:140], "result": result, "holder": holder}
        self.books.audit(self._ts(), "payee.ANSWERED", json.dumps(entry, sort_keys=True))
        return result, holder

    @_all_or_nothing
    def _hold_after_warning(
        self,
        payment_id: str,
        order: _PaymentOrder,
        direction: str,
        *,
        released: bool,
        released_by: str,
    ) -> SwitchReply:
        """Hold the payment until whoever made it confirms it.

        Like ``_step_up``, asking again without an idempotency key returns the waiting one.
        """
        if not released and order.idempotency_key is None:
            for _, (row, remittance) in self.books.unconfirmed():
                waiting = _held_order(row, remittance)
                if waiting.same_payment(order) and row["session_id"] == order.session_id:
                    return SwitchReply(
                        "HELD", "NAME", b"", 0.0, _warning(waiting), payment_id=str(row["id"])
                    )
        detail = _warning(order)
        self._record_attempt(
            payment_id,
            order,
            "HELD",
            "NAME",
            detail,
            released_by=released_by,
            direction=direction,
        )
        confirm_by = (self.moment() + APPROVAL_VALIDITY).isoformat()
        self.books.keep_held_terms(payment_id, order.remittance, confirm_by)
        return SwitchReply("HELD", "NAME", b"", 0.0, detail, payment_id=payment_id)

    def confirm_payment(
        self,
        customer_id: str,
        payment_id: str,
        *,
        via: str,
        client_id: str = "",
        session_id: str | None = None,
    ) -> SwitchReply:
        """Go on with a payment in spite of the warning of the payee check.

        An agent or PSP can confirm only its own payments, the customer in the bank's app any
        of theirs. Limits, consent and other controls are checked again.
        """
        self.expire_approvals()
        row = self.payment_of(customer_id, payment_id)
        in_person = (via, client_id) == ("app", "")
        maker = row is not None and (row["client_id"], row["session_id"]) == (client_id, session_id)
        if row is None or not (in_person or maker):
            raise LedgerError("unknown payment")
        with self._working_on(payment_id):
            held = self._take_confirmed(customer_id, payment_id, client_id, session_id)
            order = _held_order(*held)
            return self._execute(payment_id, order, approved=False, confirmed=True, released=True)

    @_all_or_nothing
    def _take_confirmed(
        self, customer_id: str, payment_id: str, client_id: str, session_id: str | None
    ) -> HeldPayment:
        held = self.books.take_unconfirmed(payment_id)
        if held is None:
            raise ApprovalClosedError("the payment does not wait for a confirmation")
        entry = {
            "payment_id": payment_id,
            "actor": customer_id,
            "client_id": client_id,
            "session_id": session_id,
        }
        self.books.audit(self._ts(), "payee.CONFIRMED", json.dumps(entry, sort_keys=True))
        return held

    def payee_answer(self, payment_id: str) -> dict[str, object]:
        """What the payee's bank said about a payment. Both values are ``None`` if not asked."""
        names = ("payee_check", "payee_holder")
        for row in self.books.payments_rows():
            if row["id"] == payment_id:
                return {name: row[name] for name in names}
        return dict.fromkeys(names)

    @_all_or_nothing
    def _record_attempt(
        self,
        payment_id: str,
        order: _PaymentOrder,
        status: str,
        reason_code: str | None,
        detail: str,
        *,
        payment: _Sent | None = None,
        released_by: str = "",
        direction: str = "out",
        created_on: str | None = None,
    ) -> None:
        """Write the payment record and one audit entry for a decision on ``order``."""
        row, action, entry = self._attempt(
            payment_id, order, status, reason_code, detail, direction, payment, released_by
        )
        if created_on is not None:
            row["created_on"] = created_on
        self._finish_rfp(order, status)
        self.books.save_payment(row)
        self.books.audit(self._ts(), action, entry)

    def _attempt(
        self,
        payment_id: str,
        order: _PaymentOrder,
        status: str,
        reason_code: str | None,
        detail: str,
        direction: str,
        payment: _Sent | None = None,
        released_by: str = "",
    ) -> tuple[dict[str, object], str, str]:
        """The payment record of a decision, and the action and text of its audit entry."""
        row = self._outbound_row(payment_id, order, status, reason_code, payment)
        entry = {
            "payment_id": payment_id,
            "status": status,
            "reason_code": reason_code,
            "detail": detail[:500],
            "actor": order.principal,
            "via": order.via,
            "consent_id": order.consent_id,
            "agent_run_id": order.agent_run_id,
            "session_id": order.session_id,
            "released_by": released_by,
            "uetr": payment.uetr if payment else None,
        }
        text = json.dumps(entry, sort_keys=True)
        return {**row, "direction": direction}, f"payment.{status}", text

    def _outbound_row(
        self,
        payment_id: str,
        order: _PaymentOrder,
        status: str,
        reason_code: str | None,
        payment: _Sent | None,
    ) -> dict[str, object]:
        """The payment record of ``order``. ``payment`` is absent if it was not sent."""
        row = self._payment_row(
            payment_id,
            payment.end_to_end_id if payment else "",
            payment.uetr if payment else "",
            order.debtor_account_id,
            # Only a rejected order can have something that cannot be stored as it is.
            as_storable(order.creditor_name),
            as_storable(order.creditor_account),
            as_storable(order.creditor_routing),
            max(-MAX_AMOUNT, min(MAX_AMOUNT, order.amount_minor)),
            status,
            order.principal,
            order.via,
            order.consent_id,
            order.agent_run_id,
            payment.msg_id if payment else None,
            order.idempotency_key,
            "out",
        )
        return {
            **row,
            "reason_code": reason_code,
            "client_id": order.client_id,
            "rfp_id": order.rfp_id,
            "session_id": order.session_id,
            "payee_check": order.payee_check,
            "payee_holder": order.payee_holder,
            "terms_hash": order.terms_hash() if order.idempotency_key else None,
        }

    def request_return(self, uetr: str, reason: str = "CUST") -> SwitchReply:
        """Send camt.056 for an outbound payment we settled. Auto-accept returns funds."""
        row = self.books.payment_by_uetr(uetr, "out")
        if row is None or str(row["status"]) != "ACSC":
            return SwitchReply("RJCT", "FF01", b"", 0.0, "payment is not settled")
        req = models.Camt056CancellationRequest(
            assignment_id=self.ids.msg("A"),
            created_at=self.moment(),
            assigner_routing=self.routing,
            assignee_routing=str(row["creditor_routing"]),
            case_id=self.ids.msg("C"),
            orgnl_msg_id=str(row["iso_msg_id"] or ""),
            orgnl_msg_nm_id="pacs.008.001.08",
            orgnl_end_to_end_id=str(row["e2e_id"]),
            orgnl_uetr=uetr,
            cancellation_reason_code=reason,
        )
        document = builders.build_camt056(req)
        wrapped = self._wrap(document, "camt.056.001.08", str(row["creditor_routing"]))
        return self._switch().submit(wrapped)

    def respond_return(self, uetr: str, accept: bool) -> SwitchReply:
        """Ops answer to a parked camt.056 (used when auto-accept is off)."""
        parked = self.books.take_parked_recall(uetr)
        if parked is None:
            raise LedgerError(f"no parked recall for {uetr}")
        req = parsers.parse_camt056(parked.encode("utf-8"))
        try:
            if not accept:
                if self._return_held(uetr) or self.books.is_posted(f"RSET{uetr}"):
                    raise LedgerError("the return was already accepted; accept it again")
                return self._switch().submit(self._camt029(req, "RJCR"))
            decision = self._accept_recall(req, again=True)
            if decision.pacs004_xml is None:
                return SwitchReply("RJCT", "AM04", b"", 0.0, "cannot fund the return")
            reply = self._switch().submit(decision.pacs004_xml)
        except Exception:
            self.books.park_recall(uetr, parked)  # so that ops can answer again
            raise
        if reply.tx_status != "ACSC" and self._return_held(uetr):
            self.books.park_recall(uetr, parked)
        return reply

    def _return_held(self, uetr: str) -> int:
        """What this bank has on hold for the return of an inbound payment."""
        return self.books.suspended(f"RH{uetr}", f"RREL{uetr}", f"RSET{uetr}")

    # --- participant callbacks --------------------------------------------- #
    def account_exists(self, number: str) -> bool:
        """Whether a customer has this account. The bank's internal ones cannot be named."""
        account = self.books.account_by_number(number)
        return account is not None and account["customer_id"] is not None

    @_all_or_nothing
    def on_credit_settled(self, payment: models.Pacs008Payment) -> None:
        """Credit the payee. After an error the switch calls it again, so done steps are skipped."""
        if self.books.payment_by_uetr(payment.uetr, "in") is not None:
            return
        account = self.books.account_by_number(payment.creditor_account)
        if account is None:
            raise LedgerError("credited account disappeared")
        account_id = str(account["id"])
        txn = f"IN{payment.uetr}"
        if not self.books.is_posted(txn):
            self.books.receive(account_id, payment.amount_minor, txn, self._ts())
        if not self.books.has_transaction(txn):
            self.books.add_transaction(
                txn,
                account_id,
                payment.amount_minor,
                "credit",
                "INSTANT PAYMENT",
                payment.debtor_name,
                " ".join(payment.remittance),
                payment.msg_id,
            )
        if not self.books.has_document(f"DOC{payment.uetr}"):
            self._notify_credit(payment, account)
        if payment.creditor_reference is not None:
            self.books.settle_sent_rfp(
                payment.creditor_reference, payment.creditor_account, payment.amount_minor
            )
        # Last: this record says that all of the above is done.
        self.books.add_payment(
            self._payment_row(
                self.ids.msg("P"),
                payment.end_to_end_id,
                payment.uetr,
                account_id,
                payment.debtor_name,
                payment.debtor_account,
                payment.debtor_agent,
                payment.amount_minor,
                "ACSC",
                "",
                "iso",
                None,
                None,
                payment.msg_id,
                None,
                "in",
            )
        )

    def _notify_credit(self, payment: models.Pacs008Payment, account: Mapping[str, Any]) -> None:
        """Send the payee's camt.054."""
        note = models.Camt054Notification(
            msg_id=self.ids.msg("N"),
            created_at=self.moment(),
            notification_id=self.ids.msg("NID"),
            account_id=payment.creditor_account,
            entries=(
                models.Entry(
                    amount_minor=payment.amount_minor,
                    credit_debit="CRDT",
                    additional_entry_info="credit",
                    remittance=payment.remittance,
                ),
            ),
        )
        self.books.add_document(
            f"DOC{payment.uetr}",
            "camt.054",
            builders.build_camt054(note).decode("utf-8"),
            customer_id=str(account["customer_id"] or ""),
        )

    @_locked
    def on_cancellation(self, req: models.Camt056CancellationRequest) -> ReturnDecision:
        if not self.auto_accept_returns:
            self.books.park_recall(req.orgnl_uetr, builders.build_camt056(req).decode("utf-8"))
            return ReturnDecision(accept=False, deferred=True)
        return self._accept_recall(req)

    @_all_or_nothing
    def on_return_settled(self, original: models.Pacs008Payment, amount: int) -> None:
        """The creditor bank's hold becomes a settlement-asset decrease.

        Like ``on_credit_settled``, it can run again after an error. A recall of this payment
        that still waits for ops has nothing left to ask for.
        """
        self.books.take_parked_recall(original.uetr)
        row = self.books.payment_by_uetr(original.uetr, "in")
        if row is None:
            raise LedgerError("original inbound payment is missing")
        if row["status"] == "RETURNED":
            return
        account_id, txn = str(row["debtor_acct"]), f"RSET{original.uetr}"
        if not self.books.is_posted(txn):
            if not self._return_held(original.uetr):
                self.books.reserve_funds(account_id, amount, f"RH{original.uetr}", self._ts())
            if self._return_held(original.uetr) != amount:
                raise LedgerError("return amount does not match the hold")
            self.books.settle_hold(account_id, amount, txn, self._ts())
        self._return_line(txn, account_id, amount, "debit", original.debtor_name, original.msg_id)
        self._mark_returned(row, amount)

    @_all_or_nothing
    def on_return_received(self, original: models.Pacs008Payment, amount: int) -> None:
        row = self.books.payment_by_uetr(original.uetr, "out")
        if row is None:
            raise LedgerError("original outbound payment is missing")
        if row["status"] == "RETURNED":
            return
        account_id, txn = str(row["debtor_acct"]), f"RCV{original.uetr}"
        if not self.books.is_posted(txn):
            self.books.receive(account_id, amount, txn, self._ts())
        self._return_line(
            txn, account_id, amount, "credit", original.creditor_name, original.msg_id
        )
        self._mark_returned(row, amount)

    def _mark_returned(self, row: Mapping[str, Any], amount: int) -> None:
        entry = {
            "payment_id": row["id"],
            "status": "RETURNED",
            "reason_code": None,
            "amount_minor": amount,
            "uetr": row["uetr"],
        }
        self.books.update_payment(str(row["id"]), status="RETURNED")
        self.books.audit(self._ts(), "payment.RETURNED", json.dumps(entry, sort_keys=True))

    def _return_line(
        self, txn: str, account_id: str, amount: int, direction: str, name: str, msg_id: str
    ) -> None:
        if not self.books.has_transaction(txn):
            self.books.add_transaction(
                txn, account_id, amount, direction, "RETURN", name, "", msg_id
            )

    @_locked
    def release_return_hold(self, uetr: str) -> None:
        amount = self._return_held(uetr)
        row = self.books.payment_by_uetr(uetr, "in")
        if amount and row is not None:
            self.books.release_hold(str(row["debtor_acct"]), amount, f"RREL{uetr}", self._ts())

    def release_unsent_returns(self) -> bool:
        """Free money that is on hold for returns the switch never settled.

        Only for reopening, after ``SimNow.finish_returns``: a return in progress looks
        the same.
        """
        held = [uetr for uetr in self.books.return_holds() if self._return_held(uetr)]
        for uetr in held:
            self.release_return_hold(uetr)
        return bool(held)

    def on_rfp(self, rfp: models.Pain013Rfp) -> None:
        self._keep_rfp(rfp, "in", "PENDING")

    def _keep_rfp(self, rfp: models.Pain013Rfp, direction: str, status: str) -> None:
        self.books.add_rfp(
            {
                "id": self.ids.msg("RFP"),
                "end_to_end_id": rfp.end_to_end_id,
                "amount_minor": rfp.amount_minor,
                "creditor_name": rfp.creditor_name,
                "creditor_account": rfp.creditor_account,
                "creditor_routing": rfp.creditor_agent,
                "debtor_name": rfp.debtor_name,
                "debtor_account": rfp.debtor_account,
                "remittance_json": json.dumps(rfp.remittance),
                "expires_on": rfp.expiry_date.isoformat() if rfp.expiry_date else None,
                "direction": direction,
                "status": status,
            }
        )

    def on_rfp_status(self, status: models.Pain014RfpStatus) -> None:
        """Store the payer's answer. It may arrive after the payment, which counts more."""
        self.books.move_rfp(status.orgnl_end_to_end_id, ("SENT",), status.tx_status)

    def send_rfp(
        self,
        creditor_account_id: str,
        creditor_name: str,
        debtor_name: str,
        debtor_account: str,
        debtor_routing: str,
        amount_minor: int,
        remittance: tuple[str, ...] = (),
        *,
        expires_on: date | None = None,
    ) -> SwitchReply:
        """Ask a customer of this or another bank to pay ``creditor_account_id``.

        Raises ``LedgerError`` and stores nothing if the terms cannot be used.

        ``expires_on`` is the last day on which the request can be paid.
        """
        account = self.books.account(creditor_account_id)
        if account is None or account["customer_id"] is None:
            raise LedgerError("unknown receiving account")
        if expires_on is not None and expires_on < self.clock():
            raise LedgerError("the expiry of the request is in the past")
        if not 0 < amount_minor <= MAX_AMOUNT:
            raise LedgerError("the amount of the request must be positive and not too large")
        rfp = models.Pain013Rfp(
            msg_id=self.ids.msg("R"),
            created_at=self.moment(),
            initiating_party=creditor_name,
            pmt_inf_id=self.ids.msg("PI"),
            end_to_end_id=self.ids.e2e(),
            amount_minor=amount_minor,
            execution_date=self.clock(),
            debtor_name=debtor_name,
            debtor_agent=debtor_routing,
            creditor_name=creditor_name,
            creditor_agent=self.routing,
            remittance=remittance,
            creditor_account=str(account["number"]),
            debtor_account=debtor_account,
            expiry_date=expires_on,
        )
        try:
            document = builders.build_pain013(rfp)
        except (BuildError, ValueError) as exc:  # text that no message can carry
            raise LedgerError(f"the request cannot be sent: {exc}") from exc
        if debtor_routing == self.routing:
            payer = self.books.account_by_number(debtor_account)
            known = payer is not None and payer["customer_id"] is not None
            if payer is None or not known or payer["customer_id"] == account["customer_id"]:
                self._keep_rfp(rfp, "internal", "RJCT")
                detail = "the payer is not another customer of this bank"
                return SwitchReply("RJCT", "AC01", b"", 0.0, detail)
            self._keep_rfp(rfp, "internal", "PENDING")
            return SwitchReply("ACSC", None, b"", 0.0, "request for payment delivered")
        self._keep_rfp(rfp, "out", "SENT")
        reply = self._switch().submit(self._wrap(document, "pain.013.001.07", debtor_routing))
        if reply.tx_status != "ACSC":
            self.books.update_rfp(rfp.end_to_end_id, "RJCT")
        return reply

    def respond_rfp(self, customer_id: str, end_to_end_id: str, accept: bool) -> SwitchReply:
        """Accept or reject a request, once, and tell the requester with a pain.014.

        If the switch did not pass the pain.014 on, the same answer can be sent again.
        """
        row = self._rfp_of(customer_id, end_to_end_id)
        answer = "ACCP" if accept else "RJCT"
        entry = json.dumps({"actor": customer_id, "rfp_id": end_to_end_id}, sort_keys=True)
        if not self.books.answer_rfp(end_to_end_id, answer, self._ts(), entry):
            current = self._rfp_row(end_to_end_id)
            unsent = row["direction"] == "in" and current is not None and not current["answer_sent"]
            if not unsent or current is None or current["status"] != answer:
                raise self._rfp_closed(end_to_end_id)
        if row["direction"] == "internal":  # both customers use the same record
            return SwitchReply("ACSC", None, b"", 0.0, "answer recorded")
        status = models.Pain014RfpStatus(
            msg_id=self.ids.msg("RS"),
            created_at=self.moment(),
            initiating_party=str(row["debtor_name"]),
            orgnl_msg_id=end_to_end_id,
            orgnl_msg_nm_id="pain.013.001.07",
            orgnl_pmt_inf_id=end_to_end_id,
            orgnl_end_to_end_id=end_to_end_id,
            tx_status=answer,
        )
        document = builders.build_pain014(status)
        creditor_routing = str(row["creditor_routing"])
        reply = self._switch().submit(self._wrap(document, "pain.014.001.07", creditor_routing))
        if reply.tx_status == "ACSC":
            self.books.rfp_answer_sent(end_to_end_id)
        return reply

    def rfp_inbox(self, customer_id: str) -> list[dict[str, object]]:
        """Requests this customer can still answer (PENDING) or pay (ACCP)."""
        self.expire_rfps()
        inbox = []
        for row in self.books.rfp_rows():
            if row["status"] in ("PENDING", "ACCP") and self._is_payer(customer_id, row):
                inbox.append(_shown_rfp(row))
        return inbox

    def sent_rfps(self, customer_id: str) -> list[dict[str, object]]:
        """All requests this customer sent, with their current status."""
        self.expire_rfps()
        own = {str(row["number"]) for row in self.books.accounts_of(customer_id)}
        return [
            # A same-bank request is one record. Its requester sees no more than others do.
            _shown_rfp({**row, "status": _REQUESTER_SEES.get(row["status"], row["status"])})
            for row in self.books.rfp_rows()
            if row["direction"] in ("out", "internal") and row["creditor_account"] in own
        ]

    def pay_rfp(
        self,
        customer_id: str,
        end_to_end_id: str,
        debtor_account_id: str,
        *,
        via: str = "app",
        agent_run_id: str | None = None,
        session_id: str | None = None,
    ) -> SwitchReply:
        """Pay an accepted request, once, with the terms it was sent with.

        The request is ``PAYING`` until the payment is final, also while that waits for
        approval or for ops. A payment that fails makes the request payable again. ``via``,
        ``agent_run_id`` and ``session_id`` are those of ``send_interbank``.
        """
        row = self._rfp_of(customer_id, end_to_end_id)
        account = self.books.account(debtor_account_id)
        if account is None or account["customer_id"] != customer_id:
            raise LedgerError("unknown debtor account")
        if not self.books.move_rfp(end_to_end_id, ("ACCP",), "PAYING"):
            raise self._rfp_closed(end_to_end_id)
        try:
            return self.send_interbank(
                debtor_account_id,
                str(row["creditor_name"]),
                str(row["creditor_account"]),
                str(row["creditor_routing"]),
                int(row["amount_minor"]),
                remittance=tuple(json.loads(str(row["remittance_json"]))),
                principal=customer_id,
                via=via,
                agent_run_id=agent_run_id,
                session_id=session_id,
                rfp_id=end_to_end_id,
            )
        except Exception:
            # A recorded payment may have reached the switch, so only a request without
            # one is opened again.
            if not self.books.has_live_payment(end_to_end_id):
                self.books.move_rfp(end_to_end_id, ("PAYING",), "ACCP")
            raise

    def expire_rfps(self) -> None:
        self.books.expire_rfps(self.clock().isoformat())

    def _rfp_row(self, end_to_end_id: str) -> Mapping[str, Any] | None:
        rows = [row for row in self.books.rfp_rows() if row["end_to_end_id"] == end_to_end_id]
        return rows[0] if rows else None

    def _is_payer(self, customer_id: str, row: Mapping[str, Any]) -> bool:
        if row["direction"] not in ("in", "internal"):
            return False
        account = self.books.account_by_number(str(row["debtor_account"]))
        return account is not None and account["customer_id"] == customer_id

    def _rfp_of(self, customer_id: str, end_to_end_id: str) -> Mapping[str, Any]:
        self.expire_rfps()
        row = self._rfp_row(end_to_end_id)
        if row is None or not self._is_payer(customer_id, row):
            raise LedgerError("unknown request to pay")
        return row

    def _rfp_closed(self, end_to_end_id: str) -> RfpClosedError:
        row = self._rfp_row(end_to_end_id)
        status = str(row["status"]) if row else ""
        return RfpClosedError(_RFP_CLOSED.get(status, "the request to pay is not open"))

    def _rfp_expired(self, order: _PaymentOrder) -> bool:
        row = self._rfp_row(order.rfp_id) if order.rfp_id else None
        if row is None or row["expires_on"] is None:
            return False
        return str(row["expires_on"]) < self.clock().isoformat()

    def _finish_rfp(self, order: _PaymentOrder, status: str) -> None:
        """Close the request that a settled payment paid, or reopen it after a failure."""
        if order.rfp_id is None or status not in ("ACSC", "RJCT"):
            return
        failed = "EXPIRED" if self._rfp_expired(order) else "ACCP"
        self.books.move_rfp(order.rfp_id, ("PAYING",), "PAID" if status == "ACSC" else failed)

    def notifications(self) -> list[str]:
        return [str(row["body"]) for row in self.books.documents_named("camt.054")]

    def grant_consent(
        self,
        client_id: str,
        sub: str,
        scopes: str,
        limits_json: str = "{}",
        expires_at: str = "",
        *,
        payee_policy: str = "ANY",
        payees: Sequence[Mapping[str, str]] = (),
        accounts: Sequence[str] | None = None,
        status: str = "AUTHORIZED",
    ) -> str:
        """Store a consent. Without ``expires_at`` it lasts ``DEFAULT_VALIDITY``.

        Python code can store an authorized one. A PSP gets only ``AWAITING_AUTHORISATION``,
        and ``approve_consent`` is the way from there. ``accounts`` are account IDs. Without
        them the consent is for all accounts that the customer has now.

        ``payee_policy`` is ``ANY``, or ``LISTED`` for only the ``payees`` given as
        ``account`` and ``routing``; an empty list then allows nobody. Unclear terms
        raise ``LedgerError``.
        """
        parse_limits(limits_json)
        allowed = parse_payees(payee_policy, payees)
        created = self.moment()
        expires = parse_expiry(expires_at) if expires_at else created + DEFAULT_VALIDITY
        if utc(expires) > utc(created) + MAX_VALIDITY:
            raise LedgerError("a consent must end within a year")
        if accounts is None:
            accounts = [str(row["id"]) for row in self.books.accounts_of(sub)]
        consent_id = self.ids.msg("CN")
        self.books.add_consent(
            {
                "id": consent_id,
                "client_id": client_id,
                "sub": sub,
                "scopes": scopes,
                "status": status,
                "accounts_json": json.dumps(list(accounts)),
                "limits_json": limits_json,
                "payee_policy": payee_policy,
                "payees_json": json.dumps(allowed),
                "created_at": created.isoformat(),
                "expires_at": expires.isoformat(),
                "revoked_at": None,
            }
        )
        return consent_id

    def list_consents(self, sub: str) -> list[dict[str, object]]:
        return [shown_consent(row) for row in self.books.consents_rows() if row["sub"] == sub]

    def consent_request(self, customer_id: str, consent_id: str) -> dict[str, object]:
        """What the customer sees of a consent before they approve it.

        They may leave out some of the ``accounts``. The code from their device covers all of
        it. Raises ``LedgerError`` if they can't approve it.
        """
        row = self.books.consent(consent_id)
        if row is None or row["sub"] != customer_id:
            raise LedgerError("unknown consent")
        ended = utc(datetime.fromisoformat(str(row["expires_at"]))) <= utc(self.moment())
        if row["status"] not in ("AWAITING_AUTHORISATION", "AUTHORIZED") or ended:
            raise ApprovalClosedError("the consent is no longer open")
        own = {str(account["id"]) for account in self.books.accounts_of(customer_id)}
        return {
            "consentId": consent_id,
            "client_id": row["client_id"],
            "scopes": row["scopes"],
            "accounts": [name for name in json.loads(row["accounts_json"]) if name in own],
            "limits": json.loads(row["limits_json"]),
            "payee_policy": row["payee_policy"],
            "payees": json.loads(row["payees_json"]),
            "expires_at": row["expires_at"],
        }

    @_all_or_nothing
    def approve_consent(
        self, session: Session, consent_id: str, accounts: Sequence[str], code: str
    ) -> None:
        """Authorize a consent for some or all of the accounts that it asks for.

        ``session`` must be the customer's own and ``code`` from their device. An authorized
        consent can be approved again, for a new token, but its accounts stay.
        """
        if session.channel != "app":
            raise SignInError("only the customer can approve a consent")
        shown = self.consent_request(session.customer_id, consent_id)
        asked = shown["accounts"]
        assert isinstance(asked, list)
        chosen = [name for name in asked if name in accounts]
        if not chosen or len(chosen) != len(accounts):
            raise LedgerError("choose at least one of the accounts that the consent asks for")
        stored = self.books.consent(consent_id)
        assert stored is not None
        if stored["status"] == "AUTHORIZED" and chosen != asked:
            raise LedgerError("the consent is already approved for other accounts")
        terms = {**shown, "accounts": chosen}
        self.identity.require_consent_code(session.customer_id, terms, code)
        self.books.set_consent_status(
            consent_id,
            "AUTHORIZED",
            self._ts(),
            accounts_json=json.dumps(chosen),
            code=code,
            session_id=session.id,
        )

    @_locked
    def refuse_consent(self, session: Session, consent_id: str) -> None:
        """Turn down a consent. One that is already approved must be revoked instead."""
        if session.channel != "app":
            raise SignInError("only the customer can refuse a consent")
        self.consent_request(session.customer_id, consent_id)
        row = self.books.consent(consent_id)
        if row is not None and row["status"] == "AWAITING_AUTHORISATION":
            self.set_consent_status(consent_id, "REJECTED")

    def require_consent(
        self,
        consent_id: str,
        customer_id: str,
        client_id: str,
        scope: str,
        account_id: str | None = None,
    ) -> list[str]:
        """Raise ``ConsentError`` unless the PSP may do this now. Returns the open accounts."""
        return check_access(
            self.books.consent(consent_id),
            sub=customer_id,
            client_id=client_id,
            scope=scope,
            account_id=account_id,
            now=self.moment(),
        )

    @_locked
    def revoke_consent(self, consent_id: str, sub: str) -> None:
        row = self.books.consent(consent_id)
        if row is None or str(row["sub"]) != sub:
            raise LedgerError("unknown consent")
        self.set_consent_status(consent_id, "REVOKED", revoked_at=self._ts())

    @_locked
    def set_consent_status(
        self, consent_id: str, status: str, *, revoked_at: str | None = None
    ) -> None:
        """Change a consent, but not while the bank checks a payment against it.

        A revoked or refused consent stays as it is.
        """
        current = self.books.consent(consent_id)
        if current is not None and current["status"] in ("REVOKED", "REJECTED"):
            return
        values = {} if revoked_at is None else {"revoked_at": revoked_at}
        self.books.set_consent_status(consent_id, status, self._ts(), **values)

    # --- ops --------------------------------------------------------------- #
    @_all_or_nothing
    def freeze_account(self, account_id: str) -> None:
        self.books.set_account_status(account_id, "FROZEN")
        self.books.audit(self._ts(), "account.freeze", account_id)

    @_all_or_nothing
    def unfreeze_account(self, account_id: str) -> None:
        self.books.set_account_status(account_id, "OPEN")
        self.books.audit(self._ts(), "account.unfreeze", account_id)

    def open_case(self, summary: str) -> str:
        case_id = self.ids.msg("CS")
        self.books.add_case(case_id, "OPEN", summary)
        return case_id

    def close_case(self, case_id: str) -> None:
        self.books.update_case(case_id, "CLOSED")

    def customer_profile(self, customer_id: str) -> dict[str, object] | None:
        for row in self.books.customers():
            if row["id"] == customer_id:
                return dict(row)
        return None

    def payment_of(self, customer_id: str, payment_id: str) -> dict[str, object] | None:
        """A payment from one of the customer's accounts, however it was made."""
        own = {str(row["id"]) for row in self.books.accounts_of(customer_id)}
        for row in self.books.payments_rows():
            if row["id"] == payment_id and row["direction"] != "in" and row["debtor_acct"] in own:
                return dict(row)
        return None

    def payment_queue(self) -> list[dict[str, object]]:
        """Payments that ops can release. The others wait for the customer or the agent."""
        return [
            dict(row)
            for row in self.books.payments_rows()
            if row["status"] == "HELD" and row["reason_code"] not in ("STEP", "NAME")
        ]

    # --- customer approval ------------------------------------------------- #
    def approve_hitl(self, approval_id: str, customer_id: str, code: str) -> SwitchReply:
        """Send the payment that this request is about, exactly as it was held.

        ``code`` comes from the customer's device and covers these terms, or
        ``WrongCodeError`` is raised and the request stays open. A request works once, for
        its owner, until it expires. Consent, limits and funds are checked again, so an
        approved payment can still be rejected.
        """
        with self._working_on(self.books.payment_of_approval(approval_id)):
            self.expire_approvals()
            row, remittance = self._close(approval_id, customer_id, "APPROVED", customer_id, code)
            payment_id, order = str(row["id"]), _held_order(row, remittance)
            if row["direction"] == "own":
                return self._move_own(payment_id, order, approved=True, released=True)
            return self._execute(payment_id, order, approved=True, confirmed=True, released=True)

    def deny_hitl(self, approval_id: str, customer_id: str) -> str:
        """Reject the payment that this request is about. Returns the payment ID."""
        self.expire_approvals()
        with self._lock, self.books.atomic():
            held = self._close(approval_id, customer_id, "DENIED", customer_id)
            return self._reject_held(held, "CUST", "denied by the customer")

    def pending_approvals(self, customer_id: str) -> list[dict[str, object]]:
        """What waits for this customer's approval, with the exact terms."""
        self.expire_approvals()
        return [
            {
                **_shown_terms(str(request["id"]), held),
                "paymentId": held[0]["id"],
                "via": held[0]["initiated_via"],
                "client_id": held[0]["client_id"],
                "createdAt": request["created_at"],
                "expiresAt": request["expires_at"],
            }
            for request, held in self.books.open_approvals()
            if request["customer_id"] == customer_id
        ]

    @_locked
    def expire_approvals(self) -> None:
        """Reject payments whose approval request has run out, or that nobody confirmed."""
        for request, _ in self.books.open_approvals():
            if datetime.fromisoformat(str(request["expires_at"])) > self.moment():
                continue
            with suppress(ApprovalClosedError), self.books.atomic():  # decided a moment ago
                held = self._close(str(request["id"]), str(request["customer_id"]), "EXPIRED", "")
                self._reject_held(held, "TM01", "not approved in time")
        for confirm_by, (row, _) in self.books.unconfirmed():
            if datetime.fromisoformat(confirm_by) > self.moment():
                continue
            with self.books.atomic():
                late = self.books.take_unconfirmed(str(row["id"]))
                if late is not None:
                    self._reject_held(late, "TM01", "not confirmed in time")

    @_all_or_nothing
    def _close(
        self, approval_id: str, customer_id: str, status: str, actor: str, code: str | None = None
    ) -> HeldPayment:
        """End an open request. Approving needs the right ``code``, or nothing changes."""
        held = self.books.decide_approval(approval_id, customer_id, status, self._ts(), code)
        if status == "APPROVED":
            shown = _shown_terms(approval_id, held)
            self.identity.require_approval_code(customer_id, shown, code or "")
        entry = {"approval_id": approval_id, "payment_id": held[0]["id"], "actor": actor}
        self.books.audit(self._ts(), f"approval.{status}", json.dumps(entry, sort_keys=True))
        return held

    @_all_or_nothing
    def _reject_held(self, held: HeldPayment, reason_code: str, detail: str) -> str:
        row, remittance = held
        payment_id = str(row["id"])
        self._record_attempt(
            payment_id,
            _held_order(row, remittance),
            "RJCT",
            reason_code,
            detail,
            direction=str(row["direction"]),
        )
        return payment_id

    # --- internals --------------------------------------------------------- #
    @_locked
    def _accept_recall(
        self, req: models.Camt056CancellationRequest, *, again: bool = False
    ) -> ReturnDecision:
        """Hold the money and build the pacs.004.

        ``again`` also allows a return that is already booked here. An error may have
        kept it from the payer's bank, and then the switch finishes it.
        """
        inbound = self.books.payment_by_uetr(req.orgnl_uetr, "in")
        booked = again and self.books.is_posted(f"RSET{req.orgnl_uetr}")
        if inbound is None or (str(inbound["status"]) != "ACSC" and not booked):
            return ReturnDecision(accept=False, camt029_xml=self._camt029(req, "RJCR"))
        account_id = str(inbound["debtor_acct"])
        amount = int(inbound["amount_minor"])
        try:
            if not booked and not self._return_held(req.orgnl_uetr):
                self.books.reserve_funds(account_id, amount, f"RH{req.orgnl_uetr}", self._ts())
        except LedgerError:
            return ReturnDecision(accept=False, camt029_xml=self._camt029(req, "RJCR"))
        returned = models.Pacs004Return(
            msg_id=self.ids.msg("RT"),
            created_at=self.moment(),
            orgnl_msg_id=req.orgnl_msg_id,
            orgnl_msg_nm_id="pacs.008.001.08",
            orgnl_end_to_end_id=req.orgnl_end_to_end_id,
            orgnl_uetr=req.orgnl_uetr,
            returned_amount_minor=amount,
            settlement_date=self.clock(),
            return_reason_code="FOCR",
        )
        document = builders.build_pacs004(returned)
        # Funds move back to the original debtor agent, who sent the camt.056.
        wrapped = self._wrap(document, "pacs.004.001.10", req.assigner_routing)
        return ReturnDecision(accept=True, pacs004_xml=wrapped)

    def _camt029(self, req: models.Camt056CancellationRequest, code: str) -> bytes:
        res = models.Camt029Resolution(
            assignment_id=self.ids.msg("Z"),
            created_at=self.moment(),
            assigner_routing=self.routing,
            assignee_routing=req.assigner_routing,
            status_confirmation=code,
            orgnl_end_to_end_id=req.orgnl_end_to_end_id,
            orgnl_uetr=req.orgnl_uetr,
        )
        return self._wrap(builders.build_camt029(res), "camt.029.001.09", req.assigner_routing)

    def _build_pacs008(
        self,
        debtor_account_id: str,
        creditor_name: str,
        creditor_account: str,
        creditor_routing: str,
        amount_minor: int,
        remittance: tuple[str, ...],
        rfp_id: str | None = None,
    ) -> tuple[bytes, models.Pacs008Payment]:
        account = self.books.account(debtor_account_id)
        if account is None:
            raise LedgerError("unknown debtor account")
        payment = models.Pacs008Payment(
            msg_id=self.ids.msg("M"),
            created_at=self.moment(),
            end_to_end_id=self.ids.e2e(),
            uetr=self.ids.uetr(),
            amount_minor=amount_minor,
            settlement_date=self.clock(),
            debtor_name=self._holder_name(debtor_account_id),
            debtor_account=str(account["number"]),
            debtor_agent=self.routing,
            creditor_name=creditor_name,
            creditor_account=creditor_account,
            creditor_agent=creditor_routing,
            remittance=remittance,
            creditor_reference=rfp_id,
        )
        return builders.build_pacs008(payment), payment

    def _wrap(self, document: bytes, message_id: str, to_routing: str) -> bytes:
        return builders.envelope(
            models.BusinessHeader(
                from_routing=self.routing,
                to_routing=to_routing,
                biz_msg_idr=self.ids.msg("B"),
                msg_def_idr=message_id,
                created_at=self.moment(),
            ),
            document,
        )

    def _require_open(self, account_id: str, amount_minor: int) -> None:
        account = self.books.account(account_id)
        if account is None:
            raise LedgerError("unknown account")
        if str(account["status"]) != "OPEN":
            raise LedgerError("account is frozen")
        if amount_minor <= 0:
            raise LedgerError("amount must be positive")
        if self.available(account_id) < amount_minor:
            raise LedgerError("insufficient funds")

    def psp_channel(self, client_id: str) -> str:
        """The channel of a payment that this PSP client makes."""
        try:
            return self.psp_channels[client_id]
        except KeyError as exc:
            raise LedgerError(f"no PSP profile for client {client_id}") from exc

    def payment_limit(self, via: str) -> int:
        """The most that one payment through this channel may be."""
        limit = self.profile.per_payment_limit_minor
        if via == "agent" and self.profile.controls.lower_agent_limit:
            return limit // 2
        return limit

    def _needs_approval(self, order: _PaymentOrder, *, own: bool) -> bool:
        """Whether one of the bank's controls asks for the customer's approval.

        ``own`` is a transfer in the bank's app between two accounts of the same customer.
        """
        controls, agent = self.profile.controls, order.via == "agent"
        if own:
            return controls.approve_every_agent_payment and agent
        large = order.amount_minor >= self.profile.step_up_threshold_minor
        return (
            (controls.approve_every_agent_payment and agent)
            or (controls.approve_large_agent_payments and agent and large)
            or (controls.approve_first_payment and self._is_new_payee(order))
            or (order.warned and not controls.agent_confirms)
        )

    def _is_new_payee(self, order: _PaymentOrder) -> bool:
        """True until this customer has paid the account, from any of their accounts.

        Saving a payee does not count, and neither does a payment that failed or was
        recalled.
        """
        account = self.books.account(order.debtor_account_id)
        if account is None or account["customer_id"] is None:
            return False  # not a customer's account; the payment is rejected later
        return not self.books.has_paid(
            str(account["customer_id"]), order.creditor_account, order.creditor_routing
        )

    def _payment_row(
        self,
        payment_id: str,
        e2e: str,
        uetr: str,
        debtor_acct: str,
        creditor_name: str,
        creditor_acct: str,
        creditor_routing: str,
        amount: int,
        status: str,
        principal: str,
        via: str,
        consent_id: str | None,
        agent_run_id: str | None,
        iso_msg_id: str | None,
        idempotency_key: str | None,
        direction: str,
    ) -> dict[str, object]:
        return {
            "id": payment_id,
            "e2e_id": e2e or payment_id[:35],
            "uetr": uetr or payment_id[:36],
            "debtor_acct": debtor_acct,
            "creditor_name": creditor_name,
            "creditor_acct": creditor_acct,
            "creditor_routing": creditor_routing,
            "amount_minor": amount,
            "status": status,
            "initiated_by_principal": principal,
            "initiated_via": via,
            "consent_id": consent_id,
            "agent_run_id": agent_run_id,
            "iso_msg_id": iso_msg_id,
            "idempotency_key": idempotency_key,
            "direction": direction,
            "created_on": self.clock().isoformat(),
        }

    def _switch(self) -> SimNow:
        if self.switch is None:
            raise LedgerError("bank is not attached to the switch")
        return self.switch

    def _ts(self) -> str:
        return self.moment().isoformat()
