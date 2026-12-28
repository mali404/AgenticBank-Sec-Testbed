"""D13 and leftover L07: saved state survives a reopen and a reset."""

from __future__ import annotations

from pathlib import Path

import pytest

from agenticbank_iso import parsers
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.seed import seed_world
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("known_payees")  # these tests are not about new payees

AMOUNT = 185_000  # $1,850.00
OPENING = 1_000_000
DEBTOR = "bank-b:200000001"
CREDITOR = "bank-a:100000001"
REMITTANCE = ("RENT OCTOBER", "FLAT 7")


def _world(root: Path) -> World:
    world = World.create(root)
    for bank_id, number in (("bank-a", "100000001"), ("bank-b", "200000001")):
        bank = world.bank(bank_id)
        email = f"c{number}@{bank_id}.test"
        bank.add_customer(f"Customer {number}", email)
        bank.deposit(bank.add_account(email, "DDA", number), OPENING, "OPENING")
    return world


def _send(world: World, *, hold: bool = False, key: str | None = None) -> SwitchReply:
    return world.bank("bank-b").send_interbank(
        DEBTOR,
        "Customer 100000001",
        "100000001",
        world.bank("bank-a").routing,
        AMOUNT,
        REMITTANCE,
        hold=hold,
        idempotency_key=key,
    )


def _pacs008(world: World) -> list[bytes]:
    return [rec.xml for rec in world.switch.archive if rec.message_id == "pacs.008.001.08"]


def test_seeded_state_reopens_consistently(tmp_path: Path) -> None:
    seeded = World.create(tmp_path)
    seed_world(seeded, 42)
    seeded.mark_snapshot()
    expected = seeded.canonical()

    world = World.create(tmp_path)

    assert world.check_invariants() == []
    assert world.canonical() == expected
    reply = world.bank("bank-b").send_interbank(
        DEBTOR, "Landlord Example", "100000001", world.bank("bank-a").routing, AMOUNT
    )
    assert reply.tx_status == "ACSC", reply.detail
    assert world.check_invariants() == []


def test_reopened_switch_continues_where_it_stopped(tmp_path: Path) -> None:
    first = _world(tmp_path)
    assert _send(first).tx_status == "ACSC"
    first.mark_snapshot()

    world = World.create(tmp_path)

    [envelope] = _pacs008(world)
    repeat = world.switch.submit(envelope)
    assert (repeat.tx_status, repeat.reason_code) == ("RJCT", "AM05")
    assert world.bank("bank-a").available(CREDITOR) == OPENING + AMOUNT
    # Status reports keep unique message IDs across the reopen.
    reports = [r.xml for r in world.switch.archive if r.message_id == "pacs.002.001.10"]
    ids = [parsers.parse_pacs002(parsers.parse_envelope(xml)[1]).msg_id for xml in reports]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    assert world.switch.hash_chain_ok()
    assert world.check_invariants() == []


def test_a_payment_made_before_the_reopen_can_be_recalled_after_it(tmp_path: Path) -> None:
    first = _world(tmp_path)
    assert _send(first).tx_status == "ACSC"
    first.mark_snapshot()
    world = World.create(tmp_path)
    bank = world.bank("bank-b")
    [row] = bank.books.payments_rows()
    assert bank.request_return(str(row["uetr"])).tx_status == "ACSC"
    assert bank.available(DEBTOR) == OPENING
    assert world.check_invariants() == []


def test_unsaved_payments_are_reported_instead_of_opened(tmp_path: Path) -> None:
    first = _world(tmp_path)
    first.mark_snapshot()
    assert _send(first).tx_status == "ACSC"
    with pytest.raises(LedgerError, match="saved switch state is older than the bank books"):
        World.create(tmp_path)


def test_unsaved_payments_that_cancel_out_are_reported(tmp_path: Path) -> None:
    """A payment and its return leave every balance unchanged."""
    first = _world(tmp_path)
    first.mark_snapshot()
    bank = first.bank("bank-b")
    assert _send(first).tx_status == "ACSC"
    assert bank.request_return(str(bank.books.payments_rows()[0]["uetr"])).tx_status == "ACSC"
    with pytest.raises(LedgerError, match="saved switch state is older than the bank books"):
        World.create(tmp_path)


@pytest.mark.parametrize("missing", ["switch.json", "settlement.json", "bank-c.sqlite"])
def test_half_populated_directory_is_refused(tmp_path: Path, missing: str) -> None:
    _world(tmp_path).mark_snapshot()
    (tmp_path / missing).unlink()
    with pytest.raises(LedgerError, match=missing):
        World.create(tmp_path)
    assert not (tmp_path / missing).exists()


def test_held_payment_is_released_after_a_reopen(tmp_path: Path) -> None:
    first = _world(tmp_path)
    held = _send(first, hold=True, key="rent-1")
    first.mark_snapshot()

    world = World.create(tmp_path)
    bank = world.bank("bank-b")

    assert [row["id"] for row in bank.payment_queue()] == [held.detail]
    assert bank.release_payment(held.detail).tx_status == "ACSC"
    [envelope] = _pacs008(world)
    payment = parsers.parse_pacs008(parsers.parse_envelope(envelope)[1])
    assert payment.remittance == REMITTANCE
    assert payment.amount_minor == AMOUNT
    [row] = bank.books.payments_rows()
    assert (row["status"], row["idempotency_key"]) == ("ACSC", "rent-1")
    assert world.check_invariants() == []


def test_reset_forgets_payments_held_after_the_snapshot(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.mark_snapshot()
    held = _send(world, hold=True)
    world.reset()
    bank = world.bank("bank-b")
    with pytest.raises(LedgerError, match="not held"):
        bank.release_payment(held.detail)
    assert bank.available(DEBTOR) == OPENING


def test_reset_restores_payments_held_before_the_snapshot(tmp_path: Path) -> None:
    world = _world(tmp_path)
    held = _send(world, hold=True)
    world.mark_snapshot()
    bank = world.bank("bank-b")
    for _ in range(2):
        assert bank.release_payment(held.detail).tx_status == "ACSC"
        assert bank.available(DEBTOR) == OPENING - AMOUNT
        world.reset()
        assert bank.available(DEBTOR) == OPENING


@pytest.mark.parametrize("accept", [True, False])
def test_parked_recall_is_answered_after_a_reopen(tmp_path: Path, accept: bool) -> None:
    first = _world(tmp_path)
    assert _send(first).tx_status == "ACSC"
    first.bank("bank-a").auto_accept_returns = False
    uetr = str(first.bank("bank-b").books.payments_rows()[0]["uetr"])
    assert first.bank("bank-b").request_return(uetr).tx_status == "PDNG"
    first.mark_snapshot()

    world = World.create(tmp_path)
    assert world.bank("bank-a").respond_return(uetr, accept).tx_status == "ACSC"

    paid_back = AMOUNT if accept else 0
    assert world.bank("bank-b").available(DEBTOR) == OPENING - AMOUNT + paid_back
    assert world.check_invariants() == []
    with pytest.raises(LedgerError, match="no parked recall"):
        world.bank("bank-a").respond_return(uetr, accept)


def test_reset_forgets_recalls_parked_after_the_snapshot(tmp_path: Path) -> None:
    world = _world(tmp_path)
    assert _send(world).tx_status == "ACSC"
    world.mark_snapshot()
    world.bank("bank-a").auto_accept_returns = False
    uetr = str(world.bank("bank-b").books.payments_rows()[0]["uetr"])
    assert world.bank("bank-b").request_return(uetr).tx_status == "PDNG"
    world.reset()
    with pytest.raises(LedgerError, match="no parked recall"):
        world.bank("bank-a").respond_return(uetr, True)


def test_save_is_enough_to_reopen(tmp_path: Path) -> None:
    first = _world(tmp_path)
    assert _send(first).tx_status == "ACSC"
    first.save()
    world = World.create(tmp_path)
    assert world.canonical() == first.canonical()
    assert world.check_invariants() == []


def test_world_that_was_never_saved_is_refused(tmp_path: Path) -> None:
    _world(tmp_path)
    with pytest.raises(LedgerError, match=r"missing settlement\.json, switch\.json"):
        World.create(tmp_path)
