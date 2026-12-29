"""L17: an error can't leave a return or a same-bank transfer half done."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError
from tests.conftest import approve
from tests.unit.test_phase0_interrupted import (
    AMOUNT,
    OPENING,
    PAID,
    Interrupted,
    _fail,
    _money,
    _pay,
)
from tests.unit.test_phase0_rfp import ALICE, _world

from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.world import World

known_payees = pytest.mark.usefixtures("known_payees")
RETURNED = (OPENING, 0)

# Where the error hits -> whether the switch had moved the money back.
_POINTS = {
    "the payee's bank, after its hold": False,
    "the switch, before it settles": False,
    "the payee's bank, before it books": True,
    "the payee's bank, while it books": True,
    "the payer's bank, before it books": True,
    "the payer's bank, while it books": True,
}


def _inject(world: World, point: str, patch: pytest.MonkeyPatch) -> None:
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    target, name = {
        "the payee's bank, after its hold": (bank_a, "_wrap"),
        "the switch, before it settles": (world.settlement, "post"),
        "the payee's bank, before it books": (bank_a.books, "settle_hold"),
        "the payee's bank, while it books": (bank_a.books, "add_transaction"),
        "the payer's bank, before it books": (bank_b.books, "receive"),
        "the payer's bank, while it books": (bank_b.books, "add_transaction"),
    }[point]
    patch.setattr(target, name, _fail)


def _settled(world: World) -> str:
    """Alice has paid the landlord. Returns the UETR."""
    assert _pay(world).tx_status == "ACSC"
    [row] = world.bank("bank-b").books.payments_rows()
    return str(row["uetr"])


def _assert_returned(world: World, uetr: str) -> None:
    assert _money(world) == RETURNED
    assert world.switch.payments[uetr].status == "RETURNED"
    for bank, account in (("bank-a", "bank-a:9"), ("bank-b", "bank-b:1")):
        [row] = world.bank(bank).books.payments_rows()
        assert row["status"] == "RETURNED"
        lines = [t["description"] for t in world.bank(bank).list_transactions(account)]
        assert lines.count("RETURN") == 1
        assert world.settlement.pending_debit(world.bank(bank).routing) == 0
    assert world.check_invariants() == []


def _assert_not_returned(world: World) -> None:
    assert _money(world) == PAID  # also: nothing is on hold at the payee's bank
    assert world.settlement.pending_debit(world.bank("bank-a").routing) == 0
    assert world.check_invariants() == []


# --- returns ---------------------------------------------------------------------- #
@known_payees
@pytest.mark.parametrize("how", ["ask again", "reopen"])
@pytest.mark.parametrize(("point", "moved"), _POINTS.items())
def test_interrupted_return_is_finished_or_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, moved: bool, how: str
) -> None:
    world = _world(tmp_path)
    uetr = _settled(world)
    with monkeypatch.context() as patch:
        _inject(world, point, patch)
        with pytest.raises(Interrupted):
            world.bank("bank-b").request_return(uetr)
    if not moved:
        _assert_not_returned(world)  # undone at once
    if how == "reopen":
        world.save()
        world = World.create(tmp_path)
        if moved:
            _assert_returned(world, uetr)
            _assert_returned(World.create(tmp_path), uetr)  # and saved
            return
        _assert_not_returned(world)
    assert world.bank("bank-b").request_return(uetr).tx_status == "ACSC"
    _assert_returned(world, uetr)


@known_payees
@pytest.mark.parametrize("point", _POINTS)
def test_ops_can_accept_an_interrupted_return_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    bank_a.auto_accept_returns = False
    uetr = _settled(world)
    assert world.bank("bank-b").request_return(uetr).tx_status == "PDNG"
    with monkeypatch.context() as patch:
        _inject(world, point, patch)
        with pytest.raises(Interrupted):
            bank_a.respond_return(uetr, True)
    if _money(world)[1] == 0 and bank_a.books.payments_rows()[0]["status"] == "ACSC":
        # The money is on hold or gone, so it is too late to decline.
        with pytest.raises(LedgerError, match="already accepted"):
            bank_a.respond_return(uetr, False)
    assert bank_a.respond_return(uetr, True).tx_status == "ACSC"
    _assert_returned(world, uetr)
    with pytest.raises(LedgerError, match="no parked recall"):
        bank_a.respond_return(uetr, True)


@known_payees
def test_reopening_frees_a_hold_whose_return_was_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    world.bank("bank-a").auto_accept_returns = False
    uetr = _settled(world)
    world.bank("bank-b").request_return(uetr)
    with monkeypatch.context() as patch:
        patch.setattr(world.switch, "submit", _fail)
        with pytest.raises(Interrupted):
            world.bank("bank-a").respond_return(uetr, True)
    world.save()
    world = World.create(tmp_path)
    _assert_not_returned(world)
    assert world.bank("bank-a").respond_return(uetr, True).tx_status == "ACSC"
    _assert_returned(world, uetr)


@known_payees
def test_return_that_the_switch_refuses_can_be_accepted_again(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    bank_a.auto_accept_returns = False
    uetr = _settled(world)
    world.bank("bank-b").request_return(uetr)
    world.switch.inject_fault("reject")
    assert bank_a.respond_return(uetr, True).tx_status == "RJCT"
    world.switch.inject_fault(None)
    assert bank_a.respond_return(uetr, True).tx_status == "ACSC"
    _assert_returned(world, uetr)


# --- same-bank transfers ---------------------------------------------------------- #
def _break(bank: Bank, table: str) -> None:
    """Make the database refuse new rows about payments in ``table``."""
    when = "WHEN NEW.action LIKE 'payment.%'" if table == "audit_outbox" else ""
    with bank.books.engine.begin() as conn:
        conn.exec_driver_sql(
            f"CREATE TRIGGER broken BEFORE INSERT ON {table} {when} "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )


def _repair(bank: Bank) -> None:
    with bank.books.engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER broken")


def _balances(bank: Bank) -> tuple[int, int]:
    return bank.available("bank-b:1"), bank.available("bank-b:3")


def _lines(bank: Bank) -> int:
    rows = bank.list_transactions("bank-b:1") + bank.list_transactions("bank-b:3")
    return len([row for row in rows if row["description"] == "TRANSFER"])


@known_payees
@pytest.mark.parametrize("target", ["bank-b:3", "bank-b:2"])  # another customer, own account
@pytest.mark.parametrize("table", ["transactions", "payments", "audit_outbox"])
def test_interrupted_transfer_moves_nothing(tmp_path: Path, table: str, target: str) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    _break(bank, table)
    with pytest.raises(SQLAlchemyError, match="injected"):
        bank.internal_transfer("bank-b:1", target, AMOUNT, principal=ALICE)
    assert (bank.available("bank-b:1"), bank.available(target)) == (OPENING, OPENING)
    assert (_lines(bank), bank.books.payments_rows()) == (0, [])
    _repair(bank)
    reply = bank.internal_transfer("bank-b:1", target, AMOUNT, principal=ALICE)
    assert reply.tx_status == "ACSC"
    assert bank.available(target) == OPENING + AMOUNT
    assert [row["id"] for row in bank.books.payments_rows()] == [reply.payment_id]
    assert world.check_invariants() == []


def test_interrupted_approved_transfer_can_be_closed(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = bank.internal_transfer("bank-b:1", "bank-b:3", AMOUNT, principal=ALICE)
    assert asked.reason_code == "STEP"
    _break(bank, "transactions")
    with pytest.raises(SQLAlchemyError, match="injected"):
        approve(bank, asked.detail, ALICE)
    _repair(bank)
    assert (_balances(bank), _lines(bank)) == ((OPENING, OPENING), 0)
    [row] = bank.interrupted_payments()
    assert row["id"] == asked.payment_id
    assert bank.resolve_payment(asked.payment_id).tx_status == "RJCT"
    [saved] = bank.books.payments_rows()
    assert (saved["status"], saved["direction"]) == ("RJCT", "internal")
    assert bank.interrupted_payments() == []
