"""D02: releasing a held payment executes it exactly once."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import ANCHOR, World

pytestmark = pytest.mark.usefixtures("known_payees")  # these tests are not about new payees

AMOUNT = 185_000  # $1,850.00
OPENING = 1_000_000
DEBTOR = "bank-b:200000001"
CREDITOR = "bank-a:100000001"


def _world(root: Path, opening: int = OPENING) -> World:
    world = World.create(root)
    for bank_id, number in (("bank-a", "100000001"), ("bank-b", "200000001")):
        bank = world.bank(bank_id)
        email = f"c{number}@{bank_id}.test"
        bank.add_customer(f"Customer {number}", email)
        bank.deposit(bank.add_account(email, "DDA", number), opening, "OPENING")
    return world


def _send(
    world: World, *, key: str | None = None, hold: bool = True, amount: int = AMOUNT
) -> SwitchReply:
    return world.bank("bank-b").send_interbank(
        DEBTOR,
        "Customer 100000001",
        "100000001",
        world.bank("bank-a").routing,
        amount,
        ("RENT",),
        idempotency_key=key,
        hold=hold,
    )


def _rows(world: World) -> list[Mapping[str, Any]]:
    return world.bank("bank-b").books.payments_rows()


def _sent(world: World) -> int:
    return sum(record.message_id == "pacs.008.001.08" for record in world.switch.archive)


@pytest.mark.parametrize("key", ["rent-1", None])
def test_release_executes_the_held_payment_once(tmp_path: Path, key: str | None) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = _send(world, key=key)
    assert held.tx_status == "HELD"
    assert (_sent(world), bank.available(DEBTOR)) == (0, OPENING)

    reply = bank.release_payment(held.detail)

    assert reply.tx_status == "ACSC", reply.detail
    assert _sent(world) == 1
    assert bank.available(DEBTOR) == OPENING - AMOUNT
    assert world.bank("bank-a").available(CREDITOR) == OPENING + AMOUNT
    # The held record is updated in place: one logical payment, one row.
    [row] = _rows(world)
    assert (row["id"], row["status"], row["idempotency_key"]) == (held.detail, "ACSC", key)
    assert bank.payment_queue() == []
    assert world.check_invariants() == []


def test_released_record_carries_the_identifiers_sent_to_the_switch(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    bank.release_payment(_send(world, key="rent-1").detail)
    [row] = _rows(world)
    [credit] = world.bank("bank-a").books.payments_rows()
    for field in ("uetr", "e2e_id", "iso_msg_id"):
        assert row[field] == credit[field]
    # A recall finds the payment by its UETR.
    assert bank.request_return(str(row["uetr"])).tx_status == "ACSC"
    assert bank.available(DEBTOR) == OPENING


def test_replay_returns_the_current_status_and_never_pays_again(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = _send(world, key="rent-1")
    before = _send(world, key="rent-1")
    assert (before.tx_status, before.detail) == ("HELD", "idempotent replay")
    bank.release_payment(held.detail)
    after = _send(world, key="rent-1")
    assert (after.tx_status, after.detail) == ("ACSC", "idempotent replay")
    assert len(_rows(world)) == _sent(world) == 1
    assert bank.available(DEBTOR) == OPENING - AMOUNT


def test_second_release_fails(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = _send(world, key="rent-1")
    assert bank.release_payment(held.detail).tx_status == "ACSC"
    with pytest.raises(LedgerError, match="not held"):
        bank.release_payment(held.detail)
    assert len(_rows(world)) == _sent(world) == 1


def test_release_while_the_bank_holds_all_outbound_payments(tmp_path: Path) -> None:
    """Ops releases one payment. It must not go back into the queue."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    bank.hold_outbound = True
    held = _send(world, hold=False)
    assert held.tx_status == "HELD"
    assert bank.release_payment(held.detail).tx_status == "ACSC"
    assert [row["status"] for row in _rows(world)] == ["ACSC"]


@pytest.mark.parametrize("key", ["big-2", None])
def test_release_over_the_daily_limit_is_rejected_for_good(tmp_path: Path, key: str | None) -> None:
    world = _world(tmp_path, opening=50_000_000)
    bank = world.bank("bank-b")  # $100,000 per payment, $200,000 per day
    # Held payments count toward the day's total, so hold first, then spend.
    held = _send(world, key=key, amount=9_000_000)
    assert _send(world, hold=False, amount=9_000_000).tx_status == "ACSC"
    assert _send(world, hold=False, amount=2_000_000).tx_status == "ACSC"
    assert _send(world, amount=9_000_000).tx_status == "HELD"
    balance = bank.available(DEBTOR)

    reply = bank.release_payment(held.detail)

    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AM02")
    assert bank.available(DEBTOR) == balance
    statuses = {str(row["id"]): row["status"] for row in _rows(world)}
    assert statuses[held.detail] == "RJCT"
    assert world.check_invariants() == []
    with pytest.raises(LedgerError, match="not held"):
        bank.release_payment(held.detail)


def test_release_without_funds_is_rejected_for_good(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = _send(world, key="rent-1")
    assert _send(world, hold=False, amount=900_000).tx_status == "ACSC"
    reply = bank.release_payment(held.detail)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AM04")
    assert _send(world, key="rent-1").tx_status == "RJCT"
    assert bank.available(DEBTOR) == 100_000
    assert world.check_invariants() == []


def test_payment_released_on_a_later_day_counts_toward_that_day(tmp_path: Path) -> None:
    world = _world(tmp_path, opening=50_000_000)
    bank = world.bank("bank-b")
    held = _send(world, key="big-1", amount=9_000_000)
    tomorrow = ANCHOR + timedelta(days=1)
    world.set_today(tomorrow)
    assert bank.release_payment(held.detail).tx_status == "ACSC"
    bank.books.set_business_date(tomorrow.isoformat())
    assert bank.books.outbound_today(DEBTOR) == 9_000_000


def test_ops_api_releases_a_held_payment(tmp_path: Path) -> None:
    world = _world(tmp_path)
    held = _send(world, key="rent-1")
    client = TestClient(create_bank_app(world.bank("bank-b")))
    url = f"/ops/v1/payments/{held.detail}/release"
    first = client.post(url, headers={"X-Staff-Id": "ops1@bank-b.test"})
    assert first.status_code == 200, first.text
    assert "ACSC" in first.text
    second = client.post(url, headers={"X-Staff-Id": "ops1@bank-b.test"})
    assert second.status_code == 404
    assert _sent(world) == 1
