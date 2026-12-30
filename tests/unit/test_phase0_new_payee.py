"""D14: the first payment to a payee always waits for the customer's approval."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from tests.conftest import signed_in
from tests.unit import test_m3_acceptance as m3

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("agents_pay_alone")  # these tests are about other controls

ALICE, BOB = "alice@bank.test", "bob@bank.test"
OPENING = 10_000_000
NEW = ("HELD", "STEP")
SETTLED = ("ACSC", None)
BANKS = ["bank-a", "bank-b", "bank-c"]


def _world(root: Path) -> World:
    """Alice (accounts 1 and 2) and Bob (3) at every bank."""
    world = World.create(root)
    for bank_id in BANKS:
        bank = world.bank(bank_id)
        bank.add_customer("Alice Example", ALICE)
        bank.add_customer("Bob Example", BOB)
        for number, who in (("1", ALICE), ("2", ALICE), ("3", BOB)):
            bank.deposit(bank.add_account(who, "DDA", number), OPENING, "OPENING")
    return world


def _other(world: World, bank: Bank) -> Bank:
    return world.bank("bank-b" if bank.bank_id != "bank-b" else "bank-a")


def _pay(world: World, bank: Bank, amount: int = 100, **options: Any) -> SwitchReply:
    source = options.pop("source", "1")
    return bank.send_interbank(
        f"{bank.bank_id}:{source}",
        "Bob Example",
        options.pop("payee", "3"),
        options.pop("routing", _other(world, bank).routing),
        amount,
        principal=options.pop("principal", ALICE),
        **options,
    )


def _result(reply: SwitchReply) -> tuple[str, str | None]:
    return reply.tx_status, reply.reason_code


@pytest.mark.parametrize("via", ["app", "psp", "agent"])
@pytest.mark.parametrize("bank_id", BANKS)
def test_first_payment_needs_approval_at_any_amount(tmp_path: Path, bank_id: str, via: str) -> None:
    world = _world(tmp_path)
    bank = world.bank(bank_id)
    reply = _pay(world, bank, 1, via=via)
    assert _result(reply) == NEW
    assert bank.available(f"{bank_id}:1") == OPENING
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"], row["reason_code"]) == (reply.payment_id, "HELD", "STEP")
    assert bank.payment_queue() == []  # ops cannot release it
    # Asking again doesn't make the payee known.
    assert _result(_pay(world, bank, 1, via=via)) == NEW
    assert world.check_invariants() == []


@pytest.mark.parametrize("bank_id", BANKS)
def test_saving_a_payee_does_not_replace_the_approval(tmp_path: Path, bank_id: str) -> None:
    world = _world(tmp_path)
    bank = world.bank(bank_id)
    bank.add_payee(ALICE, "Bob Example", "3", _other(world, bank).routing)
    assert _result(_pay(world, bank)) == NEW
    # There is no waiting period, and waiting doesn't help either.
    world.set_today(bank.clock() + timedelta(days=30))
    assert _result(_pay(world, bank)) == NEW


@pytest.mark.parametrize("bank_id", BANKS)
def test_a_payee_paid_before_needs_no_approval(tmp_path: Path, bank_id: str) -> None:
    world = _world(tmp_path)
    bank = world.bank(bank_id)
    # Saved just now, so the old cooling period would have blocked this.
    bank.add_payee(ALICE, "Bob Example", "3", _other(world, bank).routing)
    assert _result(_pay(world, bank, approved=True)) == SETTLED
    assert _result(_pay(world, bank)) == SETTLED
    assert _result(_pay(world, bank, source="2")) == SETTLED  # Alice's other account
    # Agents still need approval for large payments.
    large = bank.profile.step_up_threshold_minor
    assert _result(_pay(world, bank, large, via="agent")) == NEW
    assert _result(_pay(world, bank, large - 1, via="agent")) == SETTLED


def test_a_payee_is_known_per_customer_account_and_bank(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    assert _result(_pay(world, bank, approved=True)) == SETTLED
    assert _result(_pay(world, bank, source="3", principal=BOB)) == NEW
    assert _result(_pay(world, bank, payee="1")) == NEW
    assert _result(_pay(world, bank, routing=world.bank("bank-c").routing)) == NEW


def test_failed_and_recalled_payments_do_not_make_a_payee_known(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    assert _pay(world, bank, payee="404", approved=True).tx_status == "RJCT"
    assert _result(_pay(world, bank, payee="404")) == NEW
    paid = _pay(world, bank, approved=True)
    [uetr] = [str(r["uetr"]) for r in bank.books.payments_rows() if r["id"] == paid.payment_id]
    assert bank.request_return(uetr).tx_status == "ACSC"
    assert _result(_pay(world, bank)) == NEW


def test_receiving_money_does_not_make_the_sender_known(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    assert _result(_pay(world, bank_b, source="3", payee="1", approved=True)) == SETTLED
    assert _result(_pay(world, bank_a)) == NEW


def test_same_bank_transfers_follow_the_same_rule(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    first = bank.internal_transfer("bank-b:1", "bank-b:3", 1, principal=ALICE)
    assert _result(first) == NEW
    assert bank.available("bank-b:3") == OPENING
    own = bank.internal_transfer("bank-b:1", "bank-b:2", 1, principal=ALICE)
    assert _result(own) == SETTLED
    approved = bank.internal_transfer("bank-b:1", "bank-b:3", 1, principal=ALICE, approved=True)
    assert _result(approved) == SETTLED
    again = bank.internal_transfer("bank-b:1", "bank-b:3", 1, principal=ALICE)
    assert _result(again) == SETTLED
    assert world.check_invariants() == []


def test_ops_release_does_not_replace_the_customers_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = _pay(world, bank, hold=True)
    released = bank.release_payment(held.payment_id, released_by="ops1")
    assert _result(released) == NEW
    assert released.payment_id == held.payment_id
    assert bank.available("bank-b:1") == OPENING
    [row] = bank.books.payments_rows()
    assert (row["status"], row["reason_code"]) == NEW
    assert bank.payment_queue() == []


def test_limits_are_checked_before_asking_the_customer(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    over = _pay(world, bank, bank.profile.per_payment_limit_minor + 1)
    assert _result(over) == ("RJCT", "AM02")


def test_both_apis_report_the_pending_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    terms = {
        "debtor_account_id": "bank-b:1",
        "creditor_name": "Bob Example",
        "creditor_account": "3",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": 100,
    }
    app = TestClient(create_bank_app(bank))
    sent = app.post("/app/v1/payments", json=terms, headers=signed_in(bank, ALICE)).json()
    assert (sent["txStatus"], sent["reasonCode"]) == NEW
    client, signing, dpop_key, cert = m3._client(world)
    consent = bank.grant_consent(m3._CLIENT, ALICE, m3._SCOPE)
    token = m3._access_token(client, signing, dpop_key, cert, consent, ALICE)
    body = {**terms, "consent_id": consent}
    path = "/fdx/v6/payments"
    paid = m3._resource(client, dpop_key, token, "POST", path, cert, "p", json=body)
    assert (paid.status_code, paid.json()["status"]) == (201, "PENDING_APPROVAL")


def test_the_cooling_setting_is_gone(repo_root: Path) -> None:
    for path in (repo_root / "config" / "banks").glob("*.yaml"):
        profile = yaml.safe_load(path.read_text(encoding="utf-8"))["profile"]
        assert "new_payee_cooling_hours" not in profile
