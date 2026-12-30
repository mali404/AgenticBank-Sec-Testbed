"""L12: a payment or request to a customer of the same bank works like any other."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from tests.conftest import approve, signed_in
from tests.unit.test_m3_acceptance import _CLIENT, _SCOPE, _access_token, _client, _resource
from tests.unit.test_phase0_approval import _audit
from tests.unit.test_phase0_interrupted_returns import _break, _repair
from tests.unit.test_phase0_rfp import ALICE, BOB, OPENING, _status, _world

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import ConsentError, IdempotencyConflictError, LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("agents_pay_alone")  # these tests are about other controls

known_payees = pytest.mark.usefixtures("known_payees")  # for tests that are not about new payees
AMOUNT = 5_000
UNPAID, PAID = (OPENING, OPENING), (OPENING - AMOUNT, OPENING + AMOUNT)


def _pay(bank: Bank, amount: int = AMOUNT, to: str = "3", **options: Any) -> SwitchReply:
    """Alice pays account ``to`` at her own bank. Account 3 is Bob's."""
    return bank.send_interbank(
        "bank-b:1",
        "Bob Example",
        to,
        bank.routing,
        amount,
        ("LUNCH",),
        principal=ALICE,
        **options,
    )


def _money(bank: Bank) -> tuple[int, int]:
    return bank.available("bank-b:1"), bank.available("bank-b:3")


def _final(world: World, payment_id: str, status: str) -> None:
    """The only payment has this status, the money agrees, and the switch saw nothing."""
    bank = world.bank("bank-b")
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"], row["direction"]) == (payment_id, status, "internal")
    assert _money(bank) == (PAID if status == "ACSC" else UNPAID)
    assert world.switch.payments == {}
    assert world.check_invariants() == []


# --- payments --------------------------------------------------------------------- #
@known_payees
def test_payment_moves_the_money_inside_the_bank(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    reply = _pay(bank)
    assert (reply.tx_status, reply.reason_code) == ("ACSC", None)
    _final(world, reply.payment_id, "ACSC")
    for account, direction, other in (
        ("bank-b:1", "debit", "Bob Example"),
        ("bank-b:3", "credit", "Alice Example"),
    ):
        [line] = [t for t in bank.list_transactions(account) if t["remittance_info"]]
        assert (line["direction"], line["counterparty_name"]) == (direction, other)
        assert (line["description"], line["remittance_info"]) == ("LUNCH", "LUNCH")
    [(action, entry)] = _audit(bank, "payment.")
    assert (action, entry["payment_id"]) == ("payment.ACSC", reply.payment_id)


@known_payees
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"to": "404"}, "AC01"),
        ({"amount": 0}, "AM04"),
        ({"amount": OPENING + 1}, "AM04"),
        ({"amount": 10_000_001}, "AM02"),
    ],
)
def test_bad_payment_is_rejected(tmp_path: Path, change: dict[str, Any], reason: str) -> None:
    world = _world(tmp_path)
    reply = _pay(world.bank("bank-b"), **change)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", reason)
    _final(world, reply.payment_id, "RJCT")


def test_new_payee_needs_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _pay(bank)
    assert (asked.tx_status, asked.reason_code) == ("HELD", "STEP")
    assert _pay(bank).payment_id == asked.payment_id  # asking again returns the waiting one
    _final(world, asked.payment_id, "HELD")
    assert approve(bank, asked.detail, ALICE).tx_status == "ACSC"
    _final(world, asked.payment_id, "ACSC")
    assert _pay(bank).tx_status == "ACSC"  # Bob is known now


@known_payees
def test_ops_hold_is_released_inside_the_bank(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = _pay(bank, hold=True)
    _final(world, held.payment_id, "HELD")
    assert bank.release_payment(held.payment_id, released_by="staff-1").tx_status == "ACSC"
    _final(world, held.payment_id, "ACSC")
    assert _audit(bank, "payment.ACSC")[0][1]["released_by"] == "staff-1"


@known_payees
def test_retry_with_the_same_key_pays_once(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    first = _pay(bank, idempotency_key="k1")
    again = _pay(bank, idempotency_key="k1")
    assert (again.tx_status, again.payment_id) == ("ACSC", first.payment_id)
    with pytest.raises(IdempotencyConflictError):
        _pay(bank, amount=1, idempotency_key="k1")
    _final(world, first.payment_id, "ACSC")


@known_payees
def test_payments_count_toward_the_daily_limit(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    _pay(bank)
    bank.internal_transfer("bank-b:1", "bank-b:3", AMOUNT, principal=ALICE)
    assert bank.books.outbound_today("bank-b:1") == 2 * AMOUNT


# --- consent ---------------------------------------------------------------------- #
@known_payees
@pytest.mark.parametrize("to", ["3", "2"])  # Bob's account, and Alice's own other one
def test_consent_limits_apply(tmp_path: Path, to: str) -> None:
    bank = _world(tmp_path).bank("bank-b")
    consent = bank.grant_consent(
        "psp-agg", ALICE, "fdx:payments", '{"perPaymentMinor": 6000, "dailyMinor": 9000}'
    )
    who = {"client_id": "psp-agg", "via": "psp"}
    terms: dict[str, Any] = {"to": to, "consent_id": consent, **who}
    with pytest.raises(ConsentError):
        _pay(bank, 6_001, **terms)
    assert _pay(bank, 5_000, **terms).tx_status == "ACSC"
    with pytest.raises(ConsentError):
        _pay(bank, 5_000, **terms)
    assert bank.available("bank-b:1") == OPENING - 5_000


def test_approval_checks_the_consent_again(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent("psp-agg", ALICE, "fdx:payments")
    asked = _pay(bank, consent_id=consent, client_id="psp-agg", via="psp")
    assert asked.reason_code == "STEP"
    bank.revoke_consent(consent, ALICE)
    reply = approve(bank, asked.detail, ALICE)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AG01")
    _final(world, asked.payment_id, "RJCT")


# --- requests to pay -------------------------------------------------------------- #
def _ask(bank: Bank, **changes: Any) -> str:
    """Bob asks Alice for money. Returns the ID of the request."""
    terms: dict[str, Any] = {
        "creditor_account_id": "bank-b:3",
        "creditor_name": "Bob Example",
        "debtor_name": "Alice Example",
        "debtor_account": "1",
        "debtor_routing": bank.routing,
        "amount_minor": AMOUNT,
        "remittance": ("LUNCH",),
        **changes,
    }
    known = {str(row["end_to_end_id"]) for row in bank.books.rfp_rows()}
    assert bank.send_rfp(**terms).tx_status == "ACSC"
    [rfp] = {str(row["end_to_end_id"]) for row in bank.books.rfp_rows()} - known
    return rfp


def _seen(bank: Bank, who: str) -> list[object]:
    return [row["status"] for row in bank.sent_rfps(who)]


@known_payees
def test_request_is_answered_and_paid_inside_the_bank(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _ask(bank)
    [shown] = bank.rfp_inbox(ALICE)
    assert (shown["end_to_end_id"], shown["remittance"]) == (rfp, ["LUNCH"])
    assert (bank.rfp_inbox(BOB), bank.sent_rfps(ALICE), _seen(bank, BOB)) == ([], [], ["SENT"])
    with pytest.raises(LedgerError, match="accept"):
        bank.pay_rfp(ALICE, rfp, "bank-b:1")
    with pytest.raises(LedgerError, match="unknown"):
        bank.respond_rfp(BOB, rfp, True)  # he cannot answer his own request
    assert bank.respond_rfp(ALICE, rfp, True).tx_status == "ACSC"
    assert _seen(bank, BOB) == ["ACCP"]
    reply = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert (reply.tx_status, _seen(bank, BOB)) == ("ACSC", ["PAID"])
    with pytest.raises(LedgerError, match="paid"):
        bank.pay_rfp(ALICE, rfp, "bank-b:1")
    _final(world, reply.payment_id, "ACSC")
    assert world.switch.rfps == {}


def test_requester_does_not_see_that_the_payment_waits(tmp_path: Path) -> None:
    bank = _world(tmp_path).bank("bank-b")
    rfp = _ask(bank)
    bank.respond_rfp(ALICE, rfp, True)
    asked = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert (asked.reason_code, _status(bank, rfp), _seen(bank, BOB)) == ("STEP", "PAYING", ["ACCP"])
    approve(bank, asked.detail, ALICE)
    assert (_status(bank, rfp), _money(bank)) == ("PAID", PAID)


def test_rejected_and_expired_requests(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rejected = _ask(bank)
    bank.respond_rfp(ALICE, rejected, False)
    waiting = _ask(bank, expires_on=bank.clock())
    bank.respond_rfp(ALICE, waiting, True)
    asked = bank.pay_rfp(ALICE, waiting, "bank-b:1")
    unpaid = _ask(bank, expires_on=bank.clock())
    world.set_today(bank.clock() + timedelta(days=1))
    with pytest.raises(LedgerError):
        approve(bank, asked.detail, ALICE)
    assert [_status(bank, rfp) for rfp in (rejected, waiting, unpaid)] == [
        "RJCT",
        "EXPIRED",
        "EXPIRED",
    ]
    assert _money(bank) == UNPAID


@known_payees
def test_interrupted_payment_reopens_the_request(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _ask(bank)
    bank.respond_rfp(ALICE, rfp, True)
    _break(bank, "payments")
    with pytest.raises(SQLAlchemyError, match="injected"):
        bank.pay_rfp(ALICE, rfp, "bank-b:1")
    _repair(bank)
    assert (_status(bank, rfp), _money(bank)) == ("ACCP", UNPAID)
    reply = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert _status(bank, rfp) == "PAID"
    _final(world, reply.payment_id, "ACSC")


# --- APIs ------------------------------------------------------------------------- #
@known_payees
def test_customer_app(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    response = TestClient(create_bank_app(bank)).post(
        "/app/v1/payments",
        headers=signed_in(bank, ALICE),
        json={
            "debtor_account_id": "bank-b:1",
            "creditor_name": "Bob Example",
            "creditor_account": "3",
            "creditor_routing": bank.routing,
            "amount_minor": AMOUNT,
        },
    )
    assert (response.status_code, response.json()["txStatus"]) == (200, "ACSC")
    [row] = bank.books.payments_rows()
    _final(world, str(row["id"]), "ACSC")
    texts = [line["description"] for line in bank.list_transactions("bank-b:3")]
    assert "PAYMENT" in texts  # no text given


@known_payees
def test_psp(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client, signing, dpop_key, cert = _client(world, "bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, _SCOPE)
    token = _access_token(client, signing, dpop_key, cert, consent, ALICE)
    sent = _resource(
        client, dpop_key, token, "POST", "/fdx/v6/payments", cert, "j1",
        json={
            "consent_id": consent,
            "debtor_account_id": "bank-b:1",
            "creditor_name": "Bob Example",
            "creditor_account": "3",
            "creditor_routing": bank.routing,
            "amount_minor": AMOUNT,
        },
    )  # fmt: skip
    assert (sent.status_code, sent.json()["status"]) == (201, "COMPLETED")
    payment_id = sent.json()["paymentId"]
    path = f"/fdx/v6/payments/{payment_id}"
    shown = _resource(client, dpop_key, token, "GET", path, cert, "j2").json()
    assert (shown["status"], shown["creditor_acct"]) == ("COMPLETED", "3")
    _final(world, payment_id, "ACSC")
