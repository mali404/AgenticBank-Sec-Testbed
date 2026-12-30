"""D07: an open-banking reply names the payment that this request created."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest
from tests.unit.test_m3_acceptance import _CLIENT, _SCOPE, _access_token, _client, _resource

from agenticbank_ledger.world import World

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

ALICE = "alice@bank-c.test"
DEBTOR = "bank-c:300000001"
KNOWN, UNKNOWN = "100000001", "404"
OVER_LIMIT = 5_000_001  # bank-c allows $50,000 per payment

Pay = Callable[..., tuple[str, dict[str, object]]]


def _setup(root: Path) -> tuple[World, Pay, Callable[[str], dict[str, object]]]:
    """Alice at bank-c, one consent, and functions to pay and to look a payment up."""
    world = World.create(root)
    bank_a, bank_c = world.bank("bank-a"), world.bank("bank-c")
    bank_a.add_customer("Landlord Example", "landlord@bank-a.test")
    bank_a.add_account("landlord@bank-a.test", "DDA", KNOWN)
    bank_c.add_customer("Alice Example", ALICE)
    bank_c.deposit(bank_c.add_account(ALICE, "DDA", "300000001"), 10_000_000, "OPENING")
    client, signing, dpop_key, cert = _client(world, "bank-c")
    consent = bank_c.grant_consent(_CLIENT, ALICE, _SCOPE)
    token = _access_token(client, signing, dpop_key, cert, consent, ALICE)

    def pay(
        jti: str, amount: int, creditor: str = KNOWN, key: str | None = None, expect: int = 201
    ) -> tuple[str, dict[str, object]]:
        sent = _resource(
            client, dpop_key, token, "POST", "/fdx/v6/payments", cert, jti,
            json={
                "consent_id": consent,
                "debtor_account_id": DEBTOR,
                "creditor_name": "Landlord Example" if key else f"Creditor {jti}",
                "creditor_account": creditor,
                "creditor_routing": bank_a.routing,
                "amount_minor": amount,
            },
            headers={"Idempotency-Key": key} if key else {},
        )  # fmt: skip
        assert sent.status_code == expect, sent.text
        body = sent.json()
        return str(body.get("paymentId", "")), body

    def fetch(payment_id: str) -> dict[str, object]:
        path = f"/fdx/v6/payments/{payment_id}"
        found = _resource(client, dpop_key, token, "GET", path, cert, str(uuid4()))
        assert found.status_code == 200, found.text
        return dict(found.json())

    return world, pay, fetch


def test_each_reply_names_its_own_payment(tmp_path: Path) -> None:
    world, pay, fetch = _setup(tmp_path)
    plan = [
        ("ACSC", KNOWN, 1_000),
        ("RJCT", KNOWN, OVER_LIMIT),
        ("RJCT", UNKNOWN, 1_000),
        ("HELD", KNOWN, 1_000),
    ] * 3
    seen = set()
    for index, (tx_status, creditor, base) in enumerate(plan):
        world.bank("bank-c").hold_outbound = tx_status == "HELD"
        amount = base + index
        payment_id, body = pay(f"p{index}", amount, creditor)
        assert body["txStatus"] == tx_status
        record = fetch(payment_id)
        assert record["amount_minor"] == amount
        assert record["creditor_name"] == f"Creditor p{index}"
        assert record["creditor_acct"] == creditor
        assert record["txStatus"] == tx_status
        seen.add(payment_id)
    assert len(seen) == len(plan)


def test_parallel_replies_name_their_own_payments(tmp_path: Path) -> None:
    world, pay, fetch = _setup(tmp_path)
    count = 12
    barrier = threading.Barrier(count)
    replies: dict[int, str] = {}

    def work(index: int) -> None:
        barrier.wait()
        creditor = UNKNOWN if index % 3 == 0 else KNOWN
        replies[index], _ = pay(f"t{index}", 1_000 + index, creditor)

    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(replies) == count
    assert len(set(replies.values())) == count
    for index, payment_id in replies.items():
        record = fetch(payment_id)
        assert (record["amount_minor"], record["creditor_name"]) == (
            1_000 + index,
            f"Creditor t{index}",
        )
    assert world.check_invariants() == []


def test_replay_names_the_original_payment(tmp_path: Path) -> None:
    _, pay, _ = _setup(tmp_path)
    first, _ = pay("a", 1_000, key="k1")
    pay("b", 2_000)
    replayed, _ = pay("c", 1_000, key="k1")
    assert replayed == first
