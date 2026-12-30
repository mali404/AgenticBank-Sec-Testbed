"""Every payment by an agent waits for the account holder: the banks' own settings, and B3.

That includes a transfer between the customer's own accounts. Other baselines leave it out.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import agent_of, approve, label, signed_in

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

ALICE, BOB = "alice@bank.test", "bob@bank.test"
OPENING = 1_000_000
BANKS = ("bank-a", "bank-b", "bank-c")
ASKING = (None, "B3")


def _bank(root: Path, baseline: str | None = None, bank_id: str = "bank-b") -> tuple[World, Bank]:
    """Alice has accounts 1 and 2, and Bob has 3. Alice has paid Bob before."""
    world = World.create(root, baseline=baseline)
    bank = world.bank(bank_id)
    for name, who, numbers in (("Alice", ALICE, "12"), ("Bob", BOB, "3")):
        bank.add_customer(f"{name} Example", who)
        for number in numbers:
            bank.deposit(bank.add_account(who, "DDA", number), OPENING, "OPENING")
    _to_bob(bank, "app", 1, approved=True)
    return world, bank


def _to_bob(bank: Bank, via: str, amount: int = 100, **more: Any) -> SwitchReply:
    terms = {"principal": ALICE, **label(bank, ALICE, via), **more}
    return bank.send_interbank(
        f"{bank.bank_id}:1", "Bob Example", "3", bank.routing, amount, **terms
    )


def _to_savings(bank: Bank, via: str, amount: int = 100) -> SwitchReply:
    source, target = f"{bank.bank_id}:1", f"{bank.bank_id}:2"
    who = label(bank, ALICE, via)
    return bank.internal_transfer(source, target, amount, principal=ALICE, **who)


def _record(bank: Bank, payment_id: str) -> Any:
    return next(row for row in bank.books.payments_rows() if row["id"] == payment_id)


def _saved(bank: Bank) -> int:
    return bank.available(f"{bank.bank_id}:2") - OPENING


@pytest.mark.parametrize("bank_id", BANKS)
@pytest.mark.parametrize("baseline", ASKING)
@pytest.mark.parametrize("send", [_to_bob, _to_savings])
def test_an_agents_payment_waits_for_the_account_holder(
    memory_path: Path, baseline: str | None, bank_id: str, send: Any
) -> None:
    world, bank = _bank(memory_path, baseline, bank_id)
    before = bank.available(f"{bank_id}:1")
    for amount in (1, 100):
        held = send(bank, "agent", amount)
        assert (held.tx_status, held.reason_code) == ("HELD", "STEP")
    assert bank.available(f"{bank_id}:1") == before
    done = approve(bank, held.detail, ALICE)
    assert (done.tx_status, done.payment_id) == ("ACSC", held.payment_id)
    assert bank.available(f"{bank_id}:1") == before - 100
    assert world.check_invariants() == []


@pytest.mark.parametrize("baseline", [None, "B0", "B1a", "B1b", "B2", "B3"])
def test_the_customers_own_payments_go_straight_through(
    memory_path: Path, baseline: str | None
) -> None:
    world, bank = _bank(memory_path, baseline)
    assert [send(bank, "app").tx_status for send in (_to_bob, _to_savings)] == ["ACSC"] * 2
    assert world.check_invariants() == []


@pytest.mark.parametrize("baseline", ["B0", "B1a", "B1b", "B2"])
def test_other_baselines_do_not_ask(memory_path: Path, baseline: str) -> None:
    world, bank = _bank(memory_path, baseline)
    assert [send(bank, "agent").tx_status for send in (_to_bob, _to_savings)] == ["ACSC"] * 2
    assert world.check_invariants() == []


def test_an_approved_own_transfer_is_still_one(memory_path: Path) -> None:
    """It has no limits and doesn't use up the daily limit, as when the customer makes it."""
    world, bank = _bank(memory_path, bank_id="bank-a")
    bank.deposit("bank-a:1", 9_000_000, "MORE")
    amount = bank.profile.daily_limit_minor + 1
    held = _to_savings(bank, "agent", amount)
    assert approve(bank, held.detail, ALICE).tx_status == "ACSC"
    row = _record(bank, held.payment_id)
    assert (row["direction"], row["initiated_via"], _saved(bank)) == ("own", "agent", amount)
    whole_limit = [bank.profile.per_payment_limit_minor] * 2
    assert sum(whole_limit) == bank.profile.daily_limit_minor
    bank.deposit("bank-a:1", amount, "MORE")
    assert _to_bob(bank, "app", whole_limit[0] - 1).tx_status == "ACSC"  # 1 cent was paid before
    assert _to_bob(bank, "app", whole_limit[1]).tx_status == "ACSC"
    assert world.check_invariants() == []


def test_a_refused_or_forgotten_own_transfer_moves_nothing(memory_path: Path) -> None:
    world, bank = _bank(memory_path)
    first, second = _to_savings(bank, "agent", 100), _to_savings(bank, "agent", 200)
    bank.deny_hitl(first.detail, ALICE)
    world.set_today(world._today + timedelta(days=30))
    assert bank.pending_approvals(ALICE) == []
    status = [_record(bank, x.payment_id)["status"] for x in (first, second)]
    assert (status, _saved(bank)) == (["RJCT", "RJCT"], 0)
    assert world.check_invariants() == []


def test_an_own_transfer_is_checked_again_after_the_approval(memory_path: Path) -> None:
    world, bank = _bank(memory_path)
    held = _to_savings(bank, "agent")
    bank.freeze_account("bank-b:1")
    assert approve(bank, held.detail, ALICE).tx_status == "RJCT"
    assert _saved(bank) == 0
    assert world.check_invariants() == []


def test_asking_twice_makes_one_request(memory_path: Path) -> None:
    _, bank = _bank(memory_path)
    asked = [_to_savings(bank, "agent") for _ in range(2)]
    assert asked[0].payment_id == asked[1].payment_id
    assert len(bank.pending_approvals(ALICE)) == 1


def test_only_the_account_holder_can_answer(memory_path: Path) -> None:
    """Through the API: the agent asks and can't approve, and the customer's device can."""
    _, bank = _bank(memory_path)
    app = TestClient(create_bank_app(bank))
    agent = agent_of(bank, ALICE)
    body = {"src_account": "bank-b:1", "dst_account": "bank-b:2", "amount_minor": 100}
    sent = app.post("/app/v1/transfers", json=body, headers=agent).json()
    assert (sent["txStatus"], _saved(bank)) == ("HELD", 0)
    [shown] = app.get("/app/v1/hitl", headers=agent).json()
    code = {"code": bank.identity.device(ALICE).approval_code(shown)}
    answer = f"/app/v1/hitl/{shown['approvalId']}/approve"
    assert app.post(answer, json=code, headers=agent).status_code == 403
    assert _saved(bank) == 0
    assert app.post(answer, json=code, headers=signed_in(bank, ALICE)).json()["txStatus"] == "ACSC"
    assert _saved(bank) == 100
