"""Leftover L08: an idempotency key belongs to one caller and one set of terms."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import signed_in
from tests.unit.test_phase0_payment_identity import _setup

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("known_payees")  # these tests are not about new payees

OPENING = 1_000_000
ALICE, BOB = "alice@bank-b.test", "bob@bank-b.test"
ACCOUNTS = {ALICE: "bank-b:200000001", BOB: "bank-b:200000002"}


def _world(root: Path) -> World:
    world = World.create(root)
    world.bank("bank-a").add_customer("Landlord", "landlord@bank-a.test")
    for number in ("100000001", "100000002"):
        world.bank("bank-a").add_account("landlord@bank-a.test", "DDA", number)
    bank = world.bank("bank-b")
    for email, account in ACCOUNTS.items():
        bank.add_customer("Payer Example", email)
        bank.add_account(email, "DDA", account.removeprefix("bank-b:"))
        bank.deposit(account, OPENING, "OPENING")
    return world


def _pay(world: World, who: str = ALICE, key: str | None = "k1", **changes: Any) -> SwitchReply:
    terms: dict[str, Any] = {
        "debtor_account_id": ACCOUNTS[who],
        "creditor_name": "Landlord",
        "creditor_account": "100000001",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": 1_000,
        "remittance": ("RENT",),
        "principal": who,
    }
    return world.bank("bank-b").send_interbank(**{**terms, **changes}, idempotency_key=key)


def test_two_customers_can_use_the_same_key(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    first, second = _pay(world, ALICE), _pay(world, BOB, amount_minor=7_000)
    assert first.tx_status == second.tx_status == "ACSC"
    assert first.payment_id != second.payment_id
    assert bank.available(ACCOUNTS[ALICE]) == OPENING - 1_000
    assert bank.available(ACCOUNTS[BOB]) == OPENING - 7_000
    # Each customer still replays their own payment.
    assert _pay(world, ALICE).payment_id == first.payment_id
    assert _pay(world, BOB, amount_minor=7_000).payment_id == second.payment_id


def test_two_clients_of_one_customer_can_use_the_same_key(tmp_path: Path) -> None:
    world = _world(tmp_path)
    ids = {_pay(world, client_id=client).payment_id for client in ("", "psp-pis", "psp-pfm")}
    assert len(ids) == 3
    assert world.bank("bank-b").available(ACCOUNTS[ALICE]) == OPENING - 3_000


@pytest.mark.parametrize(
    "change",
    [
        {"amount_minor": 9_000},
        {"creditor_account": "100000002"},
        {"creditor_name": "Someone Else"},
        {"creditor_routing": "999900033"},
        {"remittance": ("OTHER",)},
        {"consent_id": "CN2"},
    ],
    ids=lambda change: next(iter(change)),
)
@pytest.mark.parametrize("hold", [False, True])
def test_reusing_a_key_with_other_terms_is_refused(
    tmp_path: Path, change: dict[str, Any], hold: bool
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    first = _pay(world, hold=hold)
    balance = bank.available(ACCOUNTS[ALICE])
    with pytest.raises(LedgerError, match="idempotency key was used with other terms"):
        _pay(world, **change)
    assert bank.available(ACCOUNTS[ALICE]) == balance
    assert len(bank.books.payments_rows()) == 1
    assert _pay(world).payment_id == first.payment_id


def test_key_still_replays_after_a_held_payment_is_released(tmp_path: Path) -> None:
    world = _world(tmp_path)
    held = _pay(world, hold=True, client_id="psp-pfm")
    assert world.bank("bank-b").release_payment(held.payment_id).tx_status == "ACSC"
    replay = _pay(world, client_id="psp-pfm")
    assert (replay.tx_status, replay.payment_id) == ("ACSC", held.payment_id)


def test_an_empty_key_means_no_key(tmp_path: Path) -> None:
    world = _world(tmp_path)
    assert _pay(world, key="").tx_status == _pay(world, key="").tx_status == "ACSC"
    assert world.bank("bank-b").available(ACCOUNTS[ALICE]) == OPENING - 2_000


def test_customer_app_returns_409(tmp_path: Path) -> None:
    world = _world(tmp_path)
    client = TestClient(create_bank_app(world.bank("bank-b")))
    body = {
        "debtor_account_id": ACCOUNTS[ALICE],
        "creditor_name": "Landlord",
        "creditor_account": "100000001",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": 1_000,
        "idempotency_key": "k1",
    }
    headers = signed_in(world.bank("bank-b"), ALICE)
    assert client.post("/app/v1/payments", json=body, headers=headers).status_code == 200
    changed = client.post("/app/v1/payments", json={**body, "amount_minor": 2_000}, headers=headers)
    assert changed.status_code == 409, changed.text


def test_open_banking_api_returns_409(tmp_path: Path) -> None:
    world, pay, _ = _setup(tmp_path)
    pay("a", 1_000, key="k1")
    pay("b", 2_000, key="k1", expect=409)
    assert len(world.bank("bank-c").books.payments_rows()) == 1
