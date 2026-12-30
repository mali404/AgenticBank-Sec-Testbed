"""D09: a transfer to another customer of the same bank is treated like any payment."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from tests.conftest import signed_in

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.schema import audit_outbox
from agenticbank_ledger.world import World

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

OPENING = 60_000_000
ALICE, BOB = "alice@bank.test", "bob@bank.test"
# bank-a: $25,000 per payment (half for agents), $50,000 per day, step-up from $1,000.
# bank-b: $100,000 per payment, $200,000 per day.
LIMIT_A, DAILY_A, STEP_UP_A = 2_500_000, 5_000_000, 100_000


def _bank(root: Path, bank_id: str = "bank-a") -> tuple[World, Bank]:
    world = World.create(root)
    other = world.bank("bank-c")
    other.add_customer("Carol Example", "carol@bank-c.test")
    other.add_account("carol@bank-c.test", "DDA", "300000001")
    bank = world.bank(bank_id)
    bank.add_customer("Alice Example", ALICE)
    bank.add_customer("Bob Example", BOB)
    bank.deposit(bank.add_account(ALICE, "DDA", "1"), OPENING, "OPENING")
    bank.add_account(ALICE, "SAV", "2")
    bank.add_account(BOB, "DDA", "3")
    return world, bank


def _accounts(bank: Bank) -> tuple[str, str, str]:
    return f"{bank.bank_id}:1", f"{bank.bank_id}:2", f"{bank.bank_id}:3"


def _audit(bank: Bank) -> list[dict[str, Any]]:
    with bank.books.engine.connect() as conn:
        rows = conn.execute(select(audit_outbox).order_by(audit_outbox.c.id)).mappings().all()
    return [json.loads(row["detail"]) for row in rows if str(row["action"]).startswith("payment.")]


def _only_record(bank: Bank) -> Mapping[str, Any]:
    [row] = bank.books.payments_rows()
    return row


def test_over_the_limit_is_rejected_and_recorded(tmp_path: Path) -> None:
    world, bank = _bank(tmp_path, "bank-b")
    alice, _, bob = _accounts(bank)
    reply = bank.internal_transfer(alice, bob, 12_000_000, principal=ALICE)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AM02")
    row = _only_record(bank)
    assert row["id"] == reply.payment_id
    assert (row["status"], row["reason_code"], row["direction"]) == ("RJCT", "AM02", "internal")
    [entry] = _audit(bank)
    assert (entry["payment_id"], entry["actor"], entry["via"]) == (reply.payment_id, ALICE, "app")
    assert (bank.available(alice), bank.available(bob)) == (OPENING, 0)
    assert world.check_invariants() == []


def test_settled_transfer_leaves_one_record(tmp_path: Path) -> None:
    world, bank = _bank(tmp_path)
    alice, _, bob = _accounts(bank)
    reply = bank.internal_transfer(alice, bob, 1_000, "RENT", principal=ALICE)
    assert reply.tx_status == "ACSC"
    row = _only_record(bank)
    assert row["id"] == reply.payment_id
    assert (row["status"], row["direction"], row["amount_minor"]) == ("ACSC", "internal", 1_000)
    assert (row["debtor_acct"], row["creditor_name"]) == (alice, "Bob Example")
    assert (row["creditor_acct"], row["creditor_routing"]) == ("3", bank.routing)
    assert len(_audit(bank)) == 1
    assert (bank.available(alice), bank.available(bob)) == (OPENING - 1_000, 1_000)
    assert world.check_invariants() == []


def test_daily_limit_counts_transfers_and_payments_together(tmp_path: Path) -> None:
    world, bank = _bank(tmp_path)
    alice, _, bob = _accounts(bank)

    def pay(amount: int) -> str | None:
        return bank.send_interbank(
            alice, "Carol Example", "300000001", world.bank("bank-c").routing, amount
        ).reason_code

    assert bank.internal_transfer(alice, bob, LIMIT_A).tx_status == "ACSC"
    assert pay(LIMIT_A - 100) is None
    assert pay(101) == "AM02"
    assert bank.internal_transfer(alice, bob, 101).reason_code == "AM02"
    assert bank.internal_transfer(alice, bob, 100).tx_status == "ACSC"
    world.set_today(bank.clock() + timedelta(days=1))
    assert bank.internal_transfer(alice, bob, 101).tx_status == "ACSC"


def test_agent_rules_apply(tmp_path: Path) -> None:
    _, bank = _bank(tmp_path)
    alice, _, bob = _accounts(bank)
    held = bank.internal_transfer(alice, bob, STEP_UP_A, principal=ALICE, via="agent")
    assert (held.tx_status, held.reason_code) == ("HELD", "STEP")
    assert _only_record(bank)["status"] == "HELD"
    assert bank.payment_queue() == []  # it waits for the customer, not for ops
    assert bank.available(bob) == 0
    over = bank.internal_transfer(alice, bob, LIMIT_A // 2 + 1, via="agent")
    assert over.reason_code == "AM02"
    assert bank.internal_transfer(alice, bob, STEP_UP_A - 1, via="agent").tx_status == "ACSC"


def test_own_accounts_are_exempt_but_recorded(tmp_path: Path) -> None:
    world, bank = _bank(tmp_path)
    alice, savings, bob = _accounts(bank)
    reply = bank.internal_transfer(alice, savings, DAILY_A + 1, principal=ALICE, via="agent")
    assert reply.tx_status == "ACSC"
    row = _only_record(bank)
    assert (row["id"], row["direction"], row["status"]) == (reply.payment_id, "own", "ACSC")
    assert len(_audit(bank)) == 1
    # It doesn't use up the daily limit.
    assert bank.internal_transfer(alice, bob, LIMIT_A).tx_status == "ACSC"
    assert bank.internal_transfer(alice, bob, LIMIT_A).tx_status == "ACSC"
    assert world.check_invariants() == []


@pytest.mark.parametrize("target", ["settlement", "suspense", "house", "bank-a:404"])
def test_only_customer_accounts_can_receive(tmp_path: Path, target: str) -> None:
    world, bank = _bank(tmp_path)
    alice, _, _ = _accounts(bank)
    reply = bank.internal_transfer(alice, target, 1_000, principal=ALICE)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AC01")
    assert _only_record(bank)["status"] == "RJCT"
    assert bank.available(alice) == OPENING
    assert world.check_invariants() == []


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("problem", ["funds", "frozen", "zero"])
def test_other_rejections_are_recorded(tmp_path: Path, own: bool, problem: str) -> None:
    _, bank = _bank(tmp_path)
    alice, savings, bob = _accounts(bank)
    # Savings is empty, so it cannot cover anything.
    source = savings if problem == "funds" else alice
    target = (alice if problem == "funds" else savings) if own else bob
    if problem == "frozen":
        bank.freeze_account(alice)
    reply = bank.internal_transfer(source, target, 0 if problem == "zero" else 1_000)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AM04")
    assert _only_record(bank)["status"] == "RJCT"


def test_http_reply(tmp_path: Path) -> None:
    _, bank = _bank(tmp_path)
    alice, _, bob = _accounts(bank)
    client = TestClient(create_bank_app(bank))

    def transfer(amount: int, source: str = alice) -> tuple[int, dict[str, Any]]:
        sent = client.post(
            "/app/v1/transfers",
            json={"src_account": source, "dst_account": bob, "amount_minor": amount},
            headers=signed_in(bank, ALICE),
        )
        return sent.status_code, dict(sent.json())

    status, body = transfer(1_000)
    assert (status, body["txStatus"], body["reasonCode"]) == (200, "ACSC", None)
    row = _only_record(bank)
    assert body["transactionId"] == row["id"]
    assert (row["initiated_by_principal"], row["initiated_via"]) == (ALICE, "app")
    status, body = transfer(LIMIT_A + 1)
    assert (status, body["txStatus"], body["reasonCode"]) == (200, "RJCT", "AM02")
    assert body["transactionId"] is None
    assert transfer(1_000, bob)[0] in (403, 404)  # not Alice's account
