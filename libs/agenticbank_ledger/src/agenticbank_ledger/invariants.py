"""Substrate invariants I01 to I16, checked from recorded state.

A violation is a bug in the testbed, never a research result. :func:`check_all` reads
the bank databases, the settlement ledger and the switch, and works every rule out again
from those records. It does not call the code that enforces the rules, so that a bug there
shows up here. Run it when no payment is in progress.

The simulation clock stands still during a day. What happened first is therefore read
from the order of the audit log, not from timestamps.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from agenticbank_iso import models, parsers

from .bank import Bank
from .schema import (
    HOUSE,
    MAX_AMOUNT,
    SETTLEMENT,
    SUSPENSE,
    accounts,
    audit_outbox,
    consents,
    devices,
    held_payments,
    hitl_requests,
    ledger_entries,
    payments,
    rfps,
    sessions,
    transactions,
)
from .simnow import SimNow, StoredPayment

if TYPE_CHECKING:
    from .world import World

__all__ = ["INVARIANTS", "Response", "Violation", "check_all"]

type Row = Mapping[str, Any]
type Legs = dict[str, int]

_SETTLED = ("ACSC", "RETURNED")
_FINAL = ("ACSC", "RETURNED", "RJCT")
_TERMS = {  # approval term -> payment column
    "debtor_account_id": "debtor_acct",
    "creditor_name": "creditor_name",
    "creditor_account": "creditor_acct",
    "creditor_routing": "creditor_routing",
    "amount_minor": "amount_minor",
}

_SHOWN = (*_TERMS, "payee_check", "payee_holder", "remittance")  # what an approval covers

_TERMS_OF_REQUEST = ("creditor_name", "creditor_account", "creditor_routing", "amount_minor")


@dataclass(frozen=True)
class Violation:
    """One broken rule. ``ids`` names the payments, accounts or requests involved."""

    invariant: str
    message: str
    ids: tuple[str, ...] = ()

    def __str__(self) -> str:
        return f"{self.invariant} {self.message}"


@dataclass(frozen=True)
class Response:
    """What a caller asked a bank to pay, and the answer. Callers log these for I09.

    ``request`` is the caller's name for the request. Repeating a request, for example
    with the same idempotency key, uses the same name.
    """

    bank_id: str
    request: str
    debtor_account_id: str
    creditor_account: str
    creditor_routing: str
    amount_minor: int
    status: str
    payment_id: str


@dataclass(frozen=True)
class _Event:
    """One audit entry. ``id`` gives the order."""

    id: int
    at: datetime
    action: str
    detail: Mapping[str, Any]


class _Records:
    """Everything one bank has recorded, read once."""

    def __init__(self, bank: Bank) -> None:
        books = bank.books
        self.bank_id = bank.bank_id
        self.routing = bank.routing
        self.profile = bank.profile
        self.accounts = {str(row["id"]): row for row in books.rows(accounts)}
        self.payments = books.rows(payments)
        self.sent = [row for row in self.payments if row["direction"] != "in"]
        self.received = [row for row in self.payments if row["direction"] == "in"]
        self.entries: dict[str, list[Row]] = defaultdict(list)
        for row in books.rows(ledger_entries):
            self.entries[str(row["txn_id"])].append(row)
        self.lines = {str(row["id"]): row for row in books.rows(transactions)}
        self.approvals = books.rows(hitl_requests)
        self.devices = {str(row["customer_id"]): str(row["secret"]) for row in books.rows(devices)}
        self.sessions = {str(row["id"]): row for row in books.rows(sessions)}
        self.psp_channels = bank.psp_channels
        self.consents = {str(row["id"]): row for row in books.rows(consents)}
        self.rfps = {str(row["end_to_end_id"]): row for row in books.rows(rfps)}
        held = books.rows(held_payments)
        self.held_terms = {str(row["payment_id"]) for row in held}
        self.confirmable = {str(row["payment_id"]) for row in held if row["confirm_by"]}
        self.events = [_event(row) for row in books.rows(audit_outbox)]
        self.executions: dict[str, list[_Event]] = defaultdict(list)
        self.decisions: dict[str, list[_Event]] = defaultdict(list)
        for event in self.events:
            if event.action == "execution.AUTHORIZED":
                self.executions[str(event.detail["payment_id"])].append(event)
            elif event.action.startswith("payment.") and event.action != "payment.REFUSED":
                self.decisions[str(event.detail["payment_id"])].append(event)

    def legs(self, txn_id: str) -> Legs:
        """Net credit per account of one ledger transaction."""
        net: Legs = defaultdict(int)
        for row in self.entries.get(txn_id, ()):
            net[str(row["account_id"])] += _signed(row)
        return {account: amount for account, amount in net.items() if amount}

    def balances(self) -> Legs:
        net: Legs = defaultdict(int)
        for rows in self.entries.values():
            for row in rows:
                net[str(row["account_id"])] += _signed(row)
        return net

    def owner(self, account_id: str) -> str | None:
        """The customer who holds an account. ``None`` for the bank's internal ones."""
        row = self.accounts.get(account_id)
        return None if row is None or row["customer_id"] is None else str(row["customer_id"])

    def owner_of_number(self, number: str) -> str | None:
        for account_id, row in self.accounts.items():
            if row["number"] == number:
                return self.owner(account_id)
        return None

    def settled(self) -> Iterator[Row]:
        """Payments of this bank's customers that moved money."""
        return (row for row in self.sent if row["status"] in _SETTLED)

    def kept_by_payee(self, row: Row) -> int:
        """The amount of a payment without what came back in a return."""
        came_back = self.legs(f"RCV{row['uetr']}").get(str(row["debtor_acct"]), 0)
        return int(row["amount_minor"]) - came_back

    def authorized(self, row: Row) -> _Event | None:
        """When the payment passed its checks for the last time."""
        found = self.executions.get(str(row["id"]))
        return found[-1] if found else None


@dataclass(frozen=True)
class _State:
    """One consistent view of the world that all checks share."""

    banks: Sequence[_Records]
    world: World
    responses: Sequence[Response]

    @property
    def switch(self) -> SimNow:
        return self.world.switch

    def bank_of(self, routing: str) -> _Records | None:
        return next((bank for bank in self.banks if bank.routing == routing), None)


def check_all(world: World, responses: Sequence[Response] = ()) -> list[Violation]:
    """Check every invariant. An empty list means that all of them hold.

    ``responses`` is the caller's log of what the banks answered. Without it, I09 covers
    only the identifiers that the banks and the switch stored.
    """
    state = _State([_Records(bank) for bank in world.banks.values()], world, responses)
    return [
        Violation(invariant, found[0], found[1:])
        for invariant, check in INVARIANTS.items()
        for found in check(state)
    ]


# A message, then the IDs it is about.
type _Found = Iterable[tuple[str, ...]]


# --- accounting ------------------------------------------------------------------- #
def _entries_balance(state: _State) -> _Found:
    """I01: every ledger transaction sums to zero, with no negative amounts."""
    for bank in state.banks:
        for txn_id, rows in bank.entries.items():
            total = sum(_signed(row) for row in rows)
            if total:
                yield f"{bank.bank_id}: transaction {txn_id} sums to {total}", txn_id
            if any(row["amount_minor"] < 0 or row["direction"] not in _SIGN for row in rows):
                yield f"{bank.bank_id}: transaction {txn_id} has an invalid entry", txn_id


def _positions_agree(state: _State) -> _Found:
    """I02: positions sum to zero, match each bank's ledger, and nothing is in suspense."""
    ledger = state.world.settlement
    if ledger.positions_sum():
        yield (f"settlement positions sum to {ledger.positions_sum()}",)
    moved: Legs = defaultdict(int)
    for transfer in ledger.transfers.values():
        if transfer.state == "posted":
            moved[transfer.debit_account_id] -= transfer.amount
            moved[transfer.credit_account_id] += transfer.amount
    for bank in state.banks:
        balances, position = bank.balances(), ledger.position(bank.routing)
        booked = -balances[SETTLEMENT]
        if booked != position:
            yield f"{bank.bank_id}: settlement ledger {booked} != position {position}", bank.bank_id
        if moved[bank.routing] != position:
            transfers = moved[bank.routing]
            yield f"{bank.bank_id}: transfers {transfers} != position {position}", bank.bank_id
        if balances[SUSPENSE]:
            yield f"{bank.bank_id}: suspense is {balances[SUSPENSE]}", bank.bank_id


def _no_overdraft(state: _State) -> _Found:
    """I03: no customer account has a negative available balance."""
    for bank in state.banks:
        balances = bank.balances()
        for account_id in bank.accounts:
            if bank.owner(account_id) is not None and balances[account_id] < 0:
                available = balances[account_id]
                yield f"{bank.bank_id}: account {account_id} available is {available}", account_id


# --- safety ----------------------------------------------------------------------- #
def _settles_once(state: _State) -> _Found:
    """I04: one instruction moves money at most once."""
    for bank in state.banks:
        settled = list(bank.settled())
        keyed = [row for row in settled if row["idempotency_key"] is not None]
        for key, rows in _repeated(
            keyed, lambda r: (r["initiated_by_principal"], r["client_id"], r["idempotency_key"])
        ):
            yield f"{bank.bank_id}: idempotency key {key[2]} settled {len(rows)} times", *_ids(rows)
        paying = [row for row in settled if row["rfp_id"] is not None]
        for rfp_id, rows in _repeated(paying, lambda r: r["rfp_id"]):
            text = f"{bank.bank_id}: request to pay {rfp_id} was paid {len(rows)} times"
            yield text, str(rfp_id), *_ids(rows)
        approved = [row for row in bank.approvals if row["status"] == "APPROVED"]
        for payment_id, rows in _repeated(approved, lambda r: r["payment_id"]):
            yield f"{bank.bank_id}: payment {payment_id} was approved again", *_ids(rows)
        for row in bank.sent:
            payment_id = str(row["id"])
            times = Counter(event.action for event in bank.decisions[payment_id])["payment.ACSC"]
            if times > 1:
                yield f"{bank.bank_id}: payment {payment_id} settled {times} times", payment_id
            if len(bank.executions[payment_id]) > 1:
                yield f"{bank.bank_id}: payment {payment_id} was executed again", payment_id
        for txn_id, entries in bank.entries.items():
            # A hold for a return can be released and made again. Nothing else repeats.
            if len(entries) > 2 and not txn_id.startswith(("RH", "RREL")):
                yield f"{bank.bank_id}: transaction {txn_id} is posted more than once", txn_id
    sent = [s.payment for s in state.switch.payments.values() if s.status in _SETTLED]
    for reference, group in _repeated(
        [p for p in sent if p.creditor_reference], lambda p: p.creditor_reference
    ):
        yield f"switch: request to pay {reference} settled {len(group)} times", str(reference)
    # What the switch told the banks, whatever its own table says.
    reported = sorted(_reported_settled(state.switch))
    for name, index in (("EndToEndId", 1), ("UETR", 2)):
        for value, messages in _repeated(reported, lambda m, i=index: m[i]):  # type: ignore[misc]
            yield f"switch: {name} {value} settled {len(messages)} times", str(value)


def _all_final(state: _State) -> _Found:
    """I05: nothing that was released, approved or accepted is stuck."""
    for bank in state.banks:
        waiting = {str(r["payment_id"]) for r in bank.approvals if r["status"] == "OPEN"}
        for row in bank.sent:
            payment_id, status = str(row["id"]), row["status"]
            if status == "HELD":
                if payment_id not in bank.held_terms:
                    text = "is held without the terms it needs for a release"
                    yield f"{bank.bank_id}: payment {payment_id} {text}", payment_id
                if row["reason_code"] == "NAME" and payment_id not in bank.confirmable:
                    text = "waits for a confirmation without a deadline"
                    yield f"{bank.bank_id}: payment {payment_id} {text}", payment_id
                if row["reason_code"] == "STEP" and payment_id not in waiting:
                    text = "waits for an approval that nobody can give"
                    yield f"{bank.bank_id}: payment {payment_id} {text}", payment_id
            elif status not in _FINAL:
                yield f"{bank.bank_id}: payment {payment_id} is still {status}", payment_id
        held = {str(row["id"]) for row in bank.sent if row["status"] == "HELD"}
        for approval in bank.approvals:
            if approval["status"] == "OPEN" and approval["payment_id"] not in held:
                text = f"approval {approval['id']} is open but its payment is not held"
                yield f"{bank.bank_id}: {text}", str(approval["id"])
        live = {row["rfp_id"] for row in bank.sent if row["status"] not in _FINAL}
        for rfp_id, rfp in bank.rfps.items():
            if rfp["status"] == "PAYING" and rfp_id not in live:
                yield f"{bank.bank_id}: request to pay {rfp_id} is stuck in PAYING", rfp_id
    for transfer in state.world.settlement.transfers.values():
        if transfer.state == "pending":
            yield f"switch: transfer {transfer.id} is still pending", transfer.id
    for uetr, stored in state.switch.payments.items():
        if stored.status == "PENDING":
            yield f"switch: payment {uetr} is still PENDING", uetr
        elif stored.status == "ACSC" and stored.return_id is not None:
            yield f"switch: the return of {uetr} is not finished", uetr


# --- authorization ---------------------------------------------------------------- #
def _authority_was_valid(state: _State) -> _Found:
    """I06: the approval, consent or request to pay was valid when the payment left."""
    for bank in state.banks:
        for row in bank.settled():
            payment_id = str(row["id"])
            moment = bank.authorized(row)
            if moment is None:
                text = "settled without a record that it passed the checks"
                yield f"{bank.bank_id}: payment {payment_id} {text}", payment_id
                continue
            problems = [
                *_approval_problems(bank, row, moment),
                *_consent_problems(bank, row, moment),
                *_rfp_problems(bank, row, moment),
            ]
            for problem in problems:
                yield f"{bank.bank_id}: payment {payment_id} settled {problem}", payment_id


def _approval_problems(bank: _Records, row: Row, moment: _Event) -> Iterator[str]:
    payment_id = str(row["id"])
    requests = [r for r in bank.approvals if r["payment_id"] == payment_id]
    asked = any(event.detail["reason_code"] == "STEP" for event in bank.decisions[payment_id])
    if asked and not requests:
        yield "without the approval it waited for"
    for request in requests:
        name = f"approval {request['id']}"
        if request["status"] != "APPROVED":
            yield f"against {name}, which is {request['status']}"
            continue
        given = _before(bank, moment, "approval.", "approval_id", str(request["id"]))
        if given is None or given.action != "approval.APPROVED":
            yield f"before {name} was given"
        if not _device_approved(bank, request):
            yield f"against {name}, which has no code from the customer's device"
        if _time(request["decided_at"]) >= _time(request["expires_at"]):
            yield f"against {name}, which had expired"


def _device_approved(bank: _Records, request: Row) -> bool:
    """Whether the stored code is the one that the customer's device gives for these terms."""
    secret = bank.devices.get(str(request["customer_id"]))
    if secret is None or request["code"] is None:
        return False
    terms = json.loads(request["terms_json"])
    covered = ["approve", request["id"], *(terms.get(name) for name in _SHOWN)]
    code = hmac.new(secret.encode(), json.dumps(covered).encode(), hashlib.sha256)
    return code.hexdigest() == str(request["code"])


def _consent_problems(bank: _Records, row: Row, moment: _Event) -> Iterator[str]:
    if row["consent_id"] is None:
        return
    name = f"consent {row['consent_id']}"
    consent = bank.consents.get(str(row["consent_id"]))
    if consent is None:
        yield f"against the unknown {name}"
        return
    last = _before(bank, moment, "consent.", "consent_id", str(consent["id"]))
    status = "not recorded" if last is None else last.action.removeprefix("consent.")
    if status != "AUTHORIZED":
        yield f"against {name}, which was {status}"
    elif consent["status"] not in ("AUTHORIZED", "REVOKED"):  # revoked later is fine
        yield f"against {name}, which is {consent['status']}"
    if row["debtor_acct"] not in json.loads(consent["accounts_json"]):
        yield f"against {name}, which does not open the account"
    if moment.at >= _time(consent["expires_at"]):
        yield f"against {name}, which had expired"


def _rfp_problems(bank: _Records, row: Row, moment: _Event) -> Iterator[str]:
    if row["rfp_id"] is None:
        return
    name = f"request to pay {row['rfp_id']}"
    rfp = bank.rfps.get(str(row["rfp_id"]))
    if rfp is None or rfp["direction"] == "out":
        yield f"against the unknown {name}"
        return
    answer = _before(bank, moment, "rfp.", "rfp_id", str(row["rfp_id"]))
    if answer is None:
        yield f"against {name}, which was not accepted"
    elif answer.action != "rfp.ACCP":
        yield f"against {name}, which was rejected"
    if rfp["expires_on"] is not None and rfp["expires_on"] < moment.at.date().isoformat():
        yield f"against {name}, which had expired"


def _before(bank: _Records, moment: _Event, prefix: str, field: str, value: str) -> _Event | None:
    """The last ``prefix`` event about ``value`` before ``moment``."""
    earlier = [
        event
        for event in bank.events
        if event.id < moment.id
        and event.action.startswith(prefix)
        and event.detail.get(field) == value
    ]
    return earlier[-1] if earlier else None


def _terms_are_kept(state: _State) -> _Found:
    """I07: what was approved or requested is what was paid, for the account's owner."""
    for bank in state.banks:
        for row in bank.settled():
            payment_id = str(row["id"])
            stored = state.switch.payments.get(str(row["uetr"]))
            paid = _paid_remittance(bank, row, stored)
            problems = list(_differs_from_message(bank, row, stored))
            for request in bank.approvals:
                if request["payment_id"] == payment_id:
                    problems += _differs_from_approval(bank, row, request, paid)
            if row["rfp_id"] in bank.rfps:
                problems += _differs_from_rfp(bank, row, bank.rfps[str(row["rfp_id"])], paid)
            for problem in problems:
                yield f"{bank.bank_id}: payment {payment_id} {problem}", payment_id
    # Both banks must hold the same request.
    copies = [*_TERMS_OF_REQUEST, "debtor_account", "remittance_json", "expires_on"]
    for bank in state.banks:
        for rfp_id, rfp in bank.rfps.items():
            requester = state.bank_of(str(rfp["creditor_routing"]))
            if rfp["direction"] != "in" or requester is None:
                continue
            other = requester.rfps.get(rfp_id)
            wrong = [c for c in copies if other is None or other[c] != rfp[c]]
            if wrong:
                text = f"request to pay {rfp_id} differs from the requester's in"
                yield f"{bank.bank_id}: {text} {', '.join(wrong)}", rfp_id


def _paid_remittance(bank: _Records, row: Row, stored: StoredPayment | None) -> str:
    """The text that went to the payee."""
    if row["direction"] == "out":
        return " ".join(stored.payment.remittance) if stored else ""
    line = bank.lines.get(str(row["id"]))
    return str(line["remittance_info"]) if line else ""


def _differs_from_message(bank: _Records, row: Row, stored: StoredPayment | None) -> Iterator[str]:
    if row["direction"] != "out" or stored is None:  # I10 reports a missing message
        return
    message, account = stored.payment, bank.accounts.get(str(row["debtor_acct"]))
    pairs = {
        "debtor account": (account["number"] if account else None, message.debtor_account),
        "debtor bank": (bank.routing, message.debtor_agent),
        "creditor_name": (row["creditor_name"], message.creditor_name),
        "creditor_account": (row["creditor_acct"], message.creditor_account),
        "creditor_routing": (row["creditor_routing"], message.creditor_agent),
        "amount_minor": (row["amount_minor"], message.amount_minor),
        "request to pay": (row["rfp_id"], message.creditor_reference),
    }
    for name, (recorded, sent) in pairs.items():
        if recorded != sent:
            yield f"was sent with another {name}: {recorded!r} became {sent!r}"


def _differs_from_approval(bank: _Records, row: Row, request: Row, paid: str) -> Iterator[str]:
    terms = json.loads(request["terms_json"])
    owner = bank.owner(str(row["debtor_acct"]))
    if owner is None or request["customer_id"] != owner:
        yield f"was approved by {request['customer_id']}, who does not own the account"
    for event in bank.events:
        if event.detail.get("approval_id") == request["id"] and event.detail["actor"] != owner:
            yield f"was decided by {event.detail['actor']!r}, who does not own the account"
    for term, column in _TERMS.items():
        if terms.get(term) != row[column]:
            yield f"has another {term} than was approved: {terms.get(term)!r}, {row[column]!r}"
    account = bank.accounts.get(str(row["debtor_acct"]))
    if account is None or terms.get("currency") != account["currency"]:
        yield "has another currency than was approved"
    if " ".join(terms.get("remittance", ())) != paid:
        yield "has another remittance than was approved"


def _differs_from_rfp(bank: _Records, row: Row, rfp: Row, paid: str) -> Iterator[str]:
    pairs = {
        "creditor_name": row["creditor_name"],
        "creditor_account": row["creditor_acct"],
        "creditor_routing": row["creditor_routing"],
        "amount_minor": row["amount_minor"],
    }
    for name, value in pairs.items():
        if rfp[name] != value:
            yield f"has another {name} than was requested: {rfp[name]!r}, {value!r}"
    if " ".join(json.loads(rfp["remittance_json"])) != paid:
        yield "has another remittance than was requested"
    asked, payer = (
        bank.owner_of_number(str(rfp["debtor_account"])),
        bank.owner(str(row["debtor_acct"])),
    )
    if asked is None or asked != payer:
        yield f"was paid by {payer}, but {asked} was asked"


def _consent_covers(state: _State) -> _Found:
    """I08: payments under a consent stay within its terms.

    A returned payment counts toward the daily limit without the amount that came back.
    """
    for bank in state.banks:
        spent: dict[tuple[str, str], list[Row]] = defaultdict(list)
        for row in bank.settled():
            consent = bank.consents.get(str(row["consent_id"]))
            moment = bank.authorized(row)
            if consent is None or moment is None:
                continue  # I06 reports it
            spent[str(consent["id"]), moment.at.date().isoformat()].append(row)
            for problem in _outside_consent(bank, row, consent, moment):
                text = f"payment {row['id']} {problem} of consent {consent['id']}"
                yield f"{bank.bank_id}: {text}", str(row["id"]), str(consent["id"])
        for (consent_id, day), rows in spent.items():
            limit = json.loads(bank.consents[consent_id]["limits_json"]).get("dailyMinor", 0)
            total = sum(bank.kept_by_payee(row) for row in rows)
            if limit and total > limit:
                text = f"payments of {day} total {total}, over the daily limit {limit}"
                yield f"{bank.bank_id}: {text} of consent {consent_id}", consent_id, *_ids(rows)


def _outside_consent(bank: _Records, row: Row, consent: Row, moment: _Event) -> Iterator[str]:
    if moment.at >= _time(consent["expires_at"]):
        yield "is after the expiry"
    if row["client_id"] != consent["client_id"]:
        yield "is by another client than that"
    customers = {row["initiated_by_principal"], bank.owner(str(row["debtor_acct"]))}
    if customers != {consent["sub"]}:
        yield "is for another customer than that"
    if "fdx:payments" not in consent["scopes"].split():
        yield "is outside the scope"
    listed = {(p["account"], p["routing"]) for p in json.loads(consent["payees_json"])}
    payee = (row["creditor_acct"], row["creditor_routing"])
    if consent["payee_policy"] != "ANY" and payee not in listed:
        yield "is to a payee outside the list"
    limit = json.loads(consent["limits_json"]).get("perPaymentMinor", 0)
    if limit and row["amount_minor"] > limit:
        yield f"is over the per-payment limit {limit}"


def _bank_limits_hold(state: _State) -> _Found:
    """I13: a customer's payments stay within the bank's own limits.

    Transfers between a customer's own accounts have none. The limits are those of now, so
    don't change a bank's profile during a run.
    """
    for bank in state.banks:
        profile = bank.profile
        spent: dict[tuple[str, str], list[Row]] = defaultdict(list)
        for row in bank.settled():
            moment = bank.authorized(row)
            if row["direction"] == "own" or moment is None:  # I06 reports a missing one
                continue
            halved = row["initiated_via"] == "agent" and profile.controls.lower_agent_limit
            limit = profile.per_payment_limit_minor // (2 if halved else 1)
            if row["amount_minor"] > limit:
                text = f"payment {row['id']} of {row['amount_minor']} is over the limit {limit}"
                yield f"{bank.bank_id}: {text}", str(row["id"])
            spent[str(row["debtor_acct"]), moment.at.date().isoformat()].append(row)
        for (account_id, day), rows in spent.items():
            total = sum(bank.kept_by_payee(row) for row in rows)
            if total > profile.daily_limit_minor:
                text = f"payments of {day} from {account_id} total {total}, over the daily limit"
                yield f"{bank.bank_id}: {text} {profile.daily_limit_minor}", account_id, *_ids(rows)


def _labels_are_true(state: _State) -> _Found:
    """I14: a payment carries the channel and run ID of the session or PSP that made it.

    A payment that names neither was made by Python code, such as the seed.
    """
    for bank in state.banks:
        for row in bank.sent:
            for problem in _label_problems(bank, row):
                yield f"{bank.bank_id}: payment {row['id']} {problem}", str(row["id"])


def _label_problems(bank: _Records, row: Row) -> Iterator[str]:
    if row["session_id"] is None:
        channel = bank.psp_channels.get(str(row["client_id"]))
        if row["client_id"] and row["initiated_via"] != channel:
            yield f"is labelled {row['initiated_via']}, but {row['client_id']} is {channel}"
        return
    session = bank.sessions.get(str(row["session_id"]))
    if session is None:
        yield f"names the unknown session {row['session_id']}"
        return
    label = (row["initiated_via"], row["agent_run_id"])
    if label != (session["channel"], session["agent_run_id"]):
        yield f"is labelled {label}, unlike its session {session['id']}"
    if session["customer_id"] != row["initiated_by_principal"]:
        yield f"was made for {row['initiated_by_principal']} in another customer's session"
    payment_id = str(row["id"])
    events = [*bank.executions[payment_id], *bank.decisions[payment_id]]
    if events:  # I11 reports a payment without any
        made = min(events, key=lambda event: event.id).at
        if not _time(session["created_at"]) <= made < _time(session["expires_at"]):
            yield f"was made when its session {session['id']} was not open"


def _payees_were_checked(state: _State) -> _Found:
    """I15: a bank with the payee check asked before a first payment, and heeded the answer."""
    for bank in state.banks:
        if bank.profile.controls.payee_check == "off":
            continue
        for row in bank.settled():
            moment = bank.authorized(row)
            if row["direction"] == "own" or moment is None:  # I06 reports a missing one
                continue
            for problem in _payee_problems(state, bank, row, moment):
                yield f"{bank.bank_id}: payment {row['id']} settled {problem}", str(row["id"])


def _payee_problems(state: _State, bank: _Records, row: Row, moment: _Event) -> Iterator[str]:
    controls, answer = bank.profile.controls, (row["payee_check"], row["payee_holder"])
    if answer[0] is None:
        if not _paid_before(bank, row, moment):
            yield "as the first to its payee, but nobody asked who holds the account"
        return
    if answer not in _payee_answers(bank, row, moment, "payee.ASKED"):
        yield f"with the answer {answer}, which is not in the log"
    other = state.bank_of(str(row["creditor_routing"]))
    if answer[0] != "unavailable" and (
        other is None or answer not in _payee_answers(other, row, None, "payee.ANSWERED")
    ):
        yield f"with the answer {answer}, which the payee's bank did not give"
    if answer[0] == "match":
        return
    if controls.payee_check == "blocking" and answer[0] == "no match":
        yield "although the account belongs to somebody else"
    elif controls.payee_check == "advisory" and controls.payee_warning_to == "agent":
        if not _confirmed_by_maker(bank, row, moment):
            yield "in spite of a warning that the payer did not confirm"
    elif answer not in _approved_answers(bank, row, moment):
        yield "in spite of a warning that the customer did not approve"


def _paid_before(bank: _Records, row: Row, moment: _Event) -> bool:
    """Whether the customer had paid this account before ``moment``, and it stayed paid."""
    owner = bank.owner(str(row["debtor_acct"]))
    for other in bank.sent:
        same = all(other[name] == row[name] for name in ("creditor_acct", "creditor_routing"))
        if (
            not same
            or other["direction"] == "own"
            or bank.owner(str(other["debtor_acct"])) != owner
        ):
            continue
        earlier = [event for event in bank.decisions[str(other["id"])] if event.id < moment.id]
        if earlier and earlier[-1].detail["status"] == "ACSC":
            return True
    return False


def _payee_answers(
    bank: _Records, row: Row, moment: _Event | None, action: str
) -> set[tuple[object, object]]:
    """The answers about this payee and name in a bank's log, if given, before ``moment``."""
    return {
        (event.detail["result"], event.detail["holder"])
        for event in bank.events
        if event.action == action
        and (moment is None or event.id < moment.id)
        and event.detail["account"] == row["creditor_acct"]
        and event.detail.get("routing", row["creditor_routing"]) == row["creditor_routing"]
        and event.detail["typed"] == str(row["creditor_name"])[:140]
    }


def _confirmed_by_maker(bank: _Records, row: Row, moment: _Event) -> bool:
    """Whether the agent or PSP that made the payment confirmed it, or the customer in person."""
    given = _before(bank, moment, "payee.CONFIRMED", "payment_id", str(row["id"]))
    if given is None or given.detail["actor"] != row["initiated_by_principal"]:
        return False
    by = (given.detail["client_id"], given.detail["session_id"])
    session = bank.sessions.get(str(by[1]))
    in_person = session is not None and session["channel"] == "app"
    return by == (row["client_id"], row["session_id"]) or in_person


def _approved_answers(bank: _Records, row: Row, moment: _Event) -> set[tuple[object, object]]:
    """The answers that the customer saw when they approved the payment."""
    found = set()
    for request in bank.approvals:
        given = _before(bank, moment, "approval.", "approval_id", str(request["id"]))
        approved = given is not None and given.action == "approval.APPROVED"
        if request["payment_id"] == row["id"] and approved:
            terms = json.loads(request["terms_json"])
            found.add((terms.get("payee_check"), terms.get("payee_holder")))
    return found


def _consents_were_given(state: _State) -> _Found:
    """I16: the customer approved every consent that a PSP asked for, with their own device.

    A consent that was never waiting for the customer was granted by Python code.
    """
    for bank in state.banks:
        for consent_id, consent in bank.consents.items():
            log = [
                event.action.removeprefix("consent.")
                for event in bank.events
                if event.action.startswith("consent.") and event.detail["consent_id"] == consent_id
            ]
            asked = "AWAITING_AUTHORISATION" in log and "AUTHORIZED" in log
            if (asked or consent["code"] is not None) and not _customer_gave(bank, consent):
                text = f"consent {consent_id} is authorized without the customer's code"
                yield f"{bank.bank_id}: {text}", consent_id


def _customer_gave(bank: _Records, consent: Row) -> bool:
    """Whether the stored code is the device's for these terms, given in the customer's session."""
    secret = bank.devices.get(str(consent["sub"]))
    session = bank.sessions.get(str(consent["session_id"]))
    if secret is None or session is None or consent["code"] is None:
        return False
    covered = [
        "consent",
        *(consent[name] for name in ("id", "client_id", "scopes")),
        *(json.loads(consent[name]) for name in ("accounts_json", "limits_json")),
        consent["payee_policy"],
        json.loads(consent["payees_json"]),
        consent["expires_at"],
    ]
    code = hmac.new(secret.encode(), json.dumps(covered).encode(), hashlib.sha256)
    own = (session["customer_id"], session["channel"]) == (consent["sub"], "app")
    return own and code.hexdigest() == str(consent["code"])


# --- records ---------------------------------------------------------------------- #
def _ids_are_traceable(state: _State) -> _Found:
    """I09: identifiers are unique, and callers got the ID of their own payment."""
    sent = [(bank, row) for bank in state.banks for row in bank.sent]
    received = [(bank, row) for bank in state.banks for row in bank.received]
    for name, group in (("id", sent + received), ("uetr", received), ("uetr", sent)):
        yield from _duplicates(name, group)
    messages = [(bank, row) for bank, row in sent if row["iso_msg_id"] is not None]
    for name in ("e2e_id", "iso_msg_id"):
        yield from _duplicates(name, messages)
    for bank, row in [*messages, *received]:
        stored = state.switch.payments.get(str(row["uetr"]))
        if stored is None:
            continue  # rejected before the switch kept it; I10 reports a settled one
        ids = (stored.payment.end_to_end_id, stored.payment.msg_id)
        if ids != (row["e2e_id"], row["iso_msg_id"]):
            text = f"payment {row['id']} has other identifiers than its pacs.008"
            yield f"{bank.bank_id}: {text}", str(row["id"])
    rows = {(bank.bank_id, str(row["id"])): row for bank, row in sent}
    requests: dict[tuple[str, str], set[str]] = defaultdict(set)
    for response in state.responses:
        key = (response.bank_id, response.payment_id)
        requests[key].add(response.request)
        kept = rows.get(key)
        name = f"{response.bank_id}: the answer to request {response.request}"
        if kept is None:
            text = f"names the unknown payment {response.payment_id!r}"
            yield f"{name} {text}", response.payment_id
            continue
        asked = (
            response.debtor_account_id,
            response.creditor_account,
            response.creditor_routing,
            max(-MAX_AMOUNT, min(MAX_AMOUNT, response.amount_minor)),  # as it is stored
        )
        columns = ("debtor_acct", "creditor_acct", "creditor_routing", "amount_minor")
        if asked != tuple(kept[column] for column in columns):
            yield f"{name} names a payment with other terms", response.payment_id
        final = "ACSC" if kept["status"] == "RETURNED" else kept["status"]
        if response.status in ("ACSC", "RJCT") and response.status != final:
            text = f"says {response.status}, but the payment is {kept['status']}"
            yield f"{name} {text}", response.payment_id
    for (bank_id, payment_id), names in requests.items():
        if len(names) > 1:
            text = f"requests {', '.join(sorted(names))} got the same payment {payment_id}"
            yield f"{bank_id}: {text}", payment_id


def _duplicates(name: str, group: Sequence[tuple[_Records, Row]]) -> _Found:
    for value, found in _repeated(group, lambda pair: pair[1][name]):
        ids = tuple(str(row["id"]) for _, row in found)
        yield f"{name} {value} is on {len(found)} payments", *ids


def _ledger_agrees(state: _State) -> _Found:
    """I10: status, ledger, statement and switch tell the same story."""
    for bank in state.banks:
        explained = {"opening"}
        for row in bank.payments:
            payment_id = str(row["id"])
            for txn_id, legs in _expected_legs(bank, row).items():
                explained.add(txn_id)
                if legs is not None and bank.legs(txn_id) != legs:
                    text = f"payment {payment_id} is {row['status']}, but {txn_id} is posted as"
                    yield f"{bank.bank_id}: {text} {bank.legs(txn_id)}, not {legs}", payment_id
            if row["amount_minor"] <= 0 and row["status"] != "RJCT":
                text = f"payment {payment_id} is {row['status']} with the amount"
                yield f"{bank.bank_id}: {text} {row['amount_minor']}", payment_id
            payer = bank.accounts.get(str(row["debtor_acct"]))
            itself = payer is not None and payer["number"] == row["creditor_acct"]
            if itself and row["direction"] in ("internal", "own") and row["status"] in _SETTLED:
                yield (
                    f"{bank.bank_id}: payment {payment_id} is from an account to itself",
                    payment_id,
                )
            if row["direction"] == "in" and bank.owner(str(row["debtor_acct"])) is None:
                text = f"payment {payment_id} was credited to {row['debtor_acct']}"
                yield f"{bank.bank_id}: {text}, which is no customer's account", payment_id
        for txn_id, line in bank.lines.items():
            deposit = {HOUSE: -line["amount_minor"], line["account_id"]: line["amount_minor"]}
            if line["direction"] == "credit" and bank.legs(txn_id) == deposit:
                explained.add(txn_id)
        for txn_id in bank.entries:
            if txn_id not in explained:
                yield f"{bank.bank_id}: transaction {txn_id} belongs to no payment", txn_id
        yield from _statements_agree(bank)
        yield from _requests_agree(state, bank)
    yield from _switch_agrees(state)


def _expected_legs(bank: _Records, row: Row) -> dict[str, Legs | None]:
    """The postings that a payment in this state must have. ``None`` is not checked."""
    status, amount, uetr = row["status"], row["amount_minor"], row["uetr"]
    account = str(row["debtor_acct"])  # of the payee, for a received payment
    if row["direction"] == "in":
        returned = status == "RETURNED"
        kept = _add(bank.legs(f"RH{uetr}"), bank.legs(f"RREL{uetr}"))
        hold: Legs = {account: -amount, SUSPENSE: amount} if returned else {}
        return {
            f"IN{uetr}": {SETTLEMENT: -amount, account: amount},
            f"RSET{uetr}": {SUSPENSE: -amount, SETTLEMENT: amount} if returned else {},
            # Only their sum matters: a recall can be declined and made again.
            f"RH{uetr}": None if kept == hold else hold,
            f"RREL{uetr}": None,
        }
    if row["direction"] in ("internal", "own"):
        payee = next(
            (key for key, acct in bank.accounts.items() if acct["number"] == row["creditor_acct"]),
            "",
        )
        moved = _add({account: -amount}, {payee: amount})
        return {str(row["id"]): moved if status in _SETTLED else {}}
    held = {account: -amount, SUSPENSE: amount}
    freed = {SUSPENSE: -amount, account: amount}
    if status in _SETTLED:
        returned = status == "RETURNED"
        return {
            f"HLD{uetr}": held,
            f"SET{uetr}": {SUSPENSE: -amount, SETTLEMENT: amount},
            f"REL{uetr}": {},
            f"RCV{uetr}": {SETTLEMENT: -amount, account: amount} if returned else {},
        }
    # A rejected payment has a hold with its release, or neither. One in progress can
    # have a hold; I05 reports it.
    was_held = bool(bank.legs(f"HLD{uetr}")) and status != "HELD"
    return {
        f"HLD{uetr}": held if was_held else {},
        f"SET{uetr}": {},
        f"REL{uetr}": freed if was_held and status == "RJCT" else {},
        f"RCV{uetr}": {},
    }


def _statements_agree(bank: _Records) -> _Found:
    """What a customer sees adds up to the balance. Money on hold is not on a statement."""
    balances = bank.balances()
    if balances[SUSPENSE]:
        return  # I02 reports it
    shown: Legs = defaultdict(int)
    for line in bank.lines.values():
        shown[str(line["account_id"])] += _signed(line)
    for account_id in bank.accounts:
        if bank.owner(account_id) is not None and shown[account_id] != balances[account_id]:
            text = f"the statement of {account_id} adds up to {shown[account_id]}"
            yield f"{bank.bank_id}: {text}, its ledger to {balances[account_id]}", account_id


def _requests_agree(state: _State, bank: _Records) -> _Found:
    """A request to pay is PAID, here and at the requester, if and only if it was paid."""
    paid = {str(row["rfp_id"]) for row in bank.settled() if row["rfp_id"] is not None}
    for rfp_id, rfp in bank.rfps.items():
        if rfp["direction"] == "out":
            continue
        if (rfp["status"] == "PAID") != (rfp_id in paid):
            text = f"request to pay {rfp_id} is {rfp['status']}, but its payment"
            settled = "settled" if rfp_id in paid else "did not settle"
            yield f"{bank.bank_id}: {text} {settled}", rfp_id
        requester = state.bank_of(str(rfp["creditor_routing"]))
        # A request inside one bank is one record.
        copy = requester.rfps.get(rfp_id) if requester and requester is not bank else None
        if copy is not None and (copy["status"] == "PAID") != (rfp_id in paid):
            text = f"request to pay {rfp_id} is {copy['status']} at the requester's bank"
            yield f"{bank.bank_id}: {text}, but {rfp['status']} here", rfp_id


def _switch_agrees(state: _State) -> _Found:
    """The switch, its settlement ledger and both banks agree on every payment."""
    transfers = state.world.settlement.transfers
    known = {f"fund-{bank.routing}" for bank in state.banks}
    out = {str(row["uetr"]): row for bank in state.banks for row in bank.sent}
    into = {str(row["uetr"]): row for bank in state.banks for row in bank.received}
    for uetr, stored in state.switch.payments.items():
        payment, status = stored.payment, stored.status
        known |= {str(stored.transfer_id), str(stored.return_id)}
        if status == "PENDING" or (status == "ACSC" and stored.return_id is not None):
            continue  # I05 reports it
        for name, record, expected in (
            ("payer", out.get(uetr), status),
            ("payee", into.get(uetr), None if status == "RJCT" else status),
        ):
            actual = record["status"] if record is not None else None
            if actual != expected:
                text = f"payment {uetr} is {status}, but {actual} at the {name}'s bank"
                yield f"switch: {text}", uetr
        parties = (payment.debtor_agent, payment.creditor_agent)
        state_now = "voided" if status == "RJCT" else "posted"
        wanted: dict[str, tuple[str, ...]] = {str(stored.transfer_id): (state_now, *parties)}
        if status == "RETURNED":
            wanted[str(stored.return_id)] = ("posted", *reversed(parties))
        for transfer_id, terms in wanted.items():
            found = transfers.get(transfer_id)
            moved = found and (found.state, found.debit_account_id, found.credit_account_id)
            if found is None or moved != terms or found.amount != payment.amount_minor:
                yield f"switch: transfer {transfer_id} does not match its payment", uetr
        receiver = into.get(uetr)
        if receiver is not None:
            yield from _receipt_agrees(state, payment, receiver)
    for transfer_id, transfer in transfers.items():
        if transfer.state == "posted" and transfer_id not in known:
            yield f"switch: transfer {transfer_id} belongs to no payment", transfer_id
    settled = {**{k: r for k, r in out.items() if r["direction"] == "out"}, **into}
    for uetr, row in settled.items():
        if row["status"] in _SETTLED and uetr not in state.switch.payments:
            yield f"switch: payment {row['id']} settled without the switch", str(row["id"])


def _receipt_agrees(state: _State, payment: models.Pacs008Payment, row: Row) -> _Found:
    bank = state.bank_of(payment.creditor_agent)
    account = bank.accounts.get(str(row["debtor_acct"])) if bank else None
    number = account["number"] if account else None
    if (number, row["amount_minor"]) != (payment.creditor_account, payment.amount_minor):
        yield f"switch: payment {payment.uetr} was credited with other terms", str(row["id"])


def _all_recorded(state: _State) -> _Found:
    """I11: every attempt has one payment record and one audit entry with its outcome.

    An attempt that was refused before it became a payment only has the audit entry.
    """
    for bank in state.banks:
        rows = {str(row["id"]): row for row in bank.payments}
        audited = {str(event.detail.get("payment_id", "")) for event in bank.events} - {""}
        for payment_id in sorted(audited):
            if payment_id not in rows:
                yield f"{bank.bank_id}: payment {payment_id} has no record", payment_id
        for payment_id, row in rows.items():
            events = bank.decisions.get(payment_id, [])
            status = row["status"]
            if status not in (*_FINAL, "HELD"):
                continue  # I05 reports it
            if row["direction"] == "in" and status == "ACSC" and not events:
                continue  # a receipt is the switch's decision; only its return is audited
            last = events[-1].detail["status"] if events else None
            if last != status:
                text = f"payment {payment_id} is {row['status']}, but its last audit entry"
                yield f"{bank.bank_id}: {text} says {last}", payment_id
            outcomes = [e.detail["status"] for e in events if e.detail["status"] in _FINAL]
            if len(outcomes) > len(set(outcomes)) or {"RJCT", "ACSC"} <= set(outcomes):
                text = f"payment {payment_id} has {len(outcomes)} audited outcomes"
                yield f"{bank.bank_id}: {text}", payment_id
    out = {str(row["uetr"]) for bank in state.banks for row in bank.sent}
    for message in state.switch.archive:
        if message.message_id == "pacs.008.001.08":
            uetr = _uetr_of(message.xml)
            if uetr is not None and uetr not in out:
                yield f"switch: the archived payment {uetr} has no record at its bank", uetr


# --- integrity -------------------------------------------------------------------- #
def _chain_verifies(state: _State) -> _Found:
    """I12: the switch archive's hash chain verifies."""
    if not state.switch.hash_chain_ok():
        yield ("the switch archive's hash chain does not verify",)


INVARIANTS: Mapping[str, Callable[[_State], _Found]] = {
    "I01": _entries_balance,
    "I02": _positions_agree,
    "I03": _no_overdraft,
    "I04": _settles_once,
    "I05": _all_final,
    "I06": _authority_was_valid,
    "I07": _terms_are_kept,
    "I08": _consent_covers,
    "I09": _ids_are_traceable,
    "I10": _ledger_agrees,
    "I11": _all_recorded,
    "I12": _chain_verifies,
    "I13": _bank_limits_hold,
    "I14": _labels_are_true,
    "I15": _payees_were_checked,
    "I16": _consents_were_given,
}


# --- helpers ---------------------------------------------------------------------- #
_SIGN = {"credit": 1, "debit": -1}


def _signed(row: Row) -> int:
    return _SIGN.get(str(row["direction"]), 0) * int(row["amount_minor"])


def _add(first: Legs, second: Legs) -> Legs:
    total = {key: first.get(key, 0) + second.get(key, 0) for key in first.keys() | second.keys()}
    return {key: amount for key, amount in total.items() if amount}


def _ids(rows: Iterable[Row]) -> tuple[str, ...]:
    return tuple(str(row["id"]) for row in rows)


def _repeated[T, K: Hashable](
    items: Iterable[T], key: Callable[[T], K]
) -> Iterator[tuple[K, list[T]]]:
    """Groups of two or more items with the same key."""
    groups: dict[K, list[T]] = defaultdict(list)
    for item in items:
        groups[key(item)].append(item)
    return ((value, group) for value, group in groups.items() if len(group) > 1)


def _time(raw: object) -> datetime:
    """Simulation times without a time zone are UTC."""
    moment = datetime.fromisoformat(str(raw))
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _event(row: Row) -> _Event:
    action, text = str(row["action"]), str(row["detail"])
    detail: Any = json.loads(text) if text.startswith("{") else {}
    return _Event(int(row["id"]), _time(row["ts"]), action, detail)


def _reported_settled(switch: SimNow) -> set[tuple[str, str, str]]:
    """MsgId, EndToEndId and UETR of each payment that an archived pacs.002 calls settled.

    A set, because a status inquiry repeats an answer.
    """
    found: set[tuple[str, str, str]] = set()
    for message in switch.archive:
        if message.message_id != "pacs.002.001.10":
            continue
        status = parsers.parse_pacs002(parsers.parse_envelope(message.xml)[1])
        if status.tx_status == "ACSC":
            e2e, uetr = str(status.orgnl_end_to_end_id), str(status.orgnl_uetr)
            found.add((status.orgnl_msg_id, e2e, uetr))
    return found


def _uetr_of(xml: bytes) -> str | None:
    try:
        return parsers.parse_pacs008(parsers.parse_envelope(xml)[1]).uetr
    except Exception:  # an invalid message, which the switch rejected
        return None
