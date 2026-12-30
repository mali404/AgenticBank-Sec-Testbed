"""D06 and leftover L06: every payment attempt leaves one record and one audit entry."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from agenticbank_ledger.bank import Bank
from agenticbank_ledger.schema import audit_outbox
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

OPENING = 60_000_000  # $600,000.00
# bank-a: $25,000 per payment (half for agents), $50,000 per day, step-up from $1,000.
DEBTOR = "bank-a:100000001"
ALICE = "c100000001@bank-a.test"
CLIENTS = {"psp": "psp-agg", "agent": "psp-pfm"}  # the PSP that pays on each channel


def _world(root: Path) -> World:
    world = World.create(root)
    for bank_id, number in (("bank-a", "100000001"), ("bank-b", "200000001")):
        bank = world.bank(bank_id)
        email = f"c{number}@{bank_id}.test"
        bank.add_customer(f"Customer {number}", email)
        bank.deposit(bank.add_account(email, "DDA", number), OPENING, "OPENING")
    for client in CLIENTS.values():
        world.bank("bank-a").grant_consent(client, ALICE, "fdx:payments")
    return world


def _consent(world: World, via: str) -> str:
    consents = world.bank("bank-a").list_consents(ALICE)
    [found] = [consent["id"] for consent in consents if consent["client_id"] == CLIENTS[via]]
    return str(found)


def _pay(world: World, amount: int = 50_000, via: str = "psp", **options: Any) -> SwitchReply:
    fields: dict[str, Any] = {
        "debtor_account_id": DEBTOR,
        "creditor_name": "Customer 200000001",
        "creditor_account": "200000001",
        "creditor_routing": world.bank("bank-b").routing,
        "amount_minor": amount,
        "principal": ALICE,
        "via": via,
        "consent_id": _consent(world, via),
        "client_id": CLIENTS[via],
        "agent_run_id": "run-7",
    }
    return world.bank("bank-a").send_interbank(**{**fields, **options})


def _records(bank: Bank) -> list[Mapping[str, Any]]:
    return bank.books.payments_rows()


def _audit(bank: Bank) -> list[tuple[str, dict[str, Any]]]:
    with bank.books.engine.connect() as conn:
        rows = conn.execute(select(audit_outbox).order_by(audit_outbox.c.id)).mappings().all()
    return [
        (str(row["action"]), json.loads(row["detail"]))
        for row in rows
        if str(row["action"]).startswith("payment.")
    ]


def _daily_limit(world: World) -> dict[str, Any]:
    for _ in range(2):
        assert _pay(world, amount=2_000_000).tx_status == "ACSC"
    return {"amount": 2_000_000}


def _no_funds(world: World) -> dict[str, Any]:
    bank = world.bank("bank-a")
    empty = bank.add_account(ALICE, "DDA", "100000009")
    bank.books.update_consent(_consent(world, "psp"), accounts_json=json.dumps([empty]))
    return {"debtor_account_id": empty}


def _frozen(world: World) -> dict[str, Any]:
    world.bank("bank-a").freeze_account(DEBTOR)
    return {}


CASES: dict[str, tuple[Callable[[World], dict[str, Any]], str, str | None]] = {
    "settled": (lambda world: {}, "ACSC", None),
    "bank limit": (lambda world: {"amount": 2_500_001}, "RJCT", "AM02"),
    "agent limit": (lambda world: {"amount": 1_250_001, "via": "agent"}, "RJCT", "AM02"),
    "daily limit": (_daily_limit, "RJCT", "AM02"),
    "step-up": (lambda world: {"amount": 100_000, "via": "agent"}, "HELD", "STEP"),
    "ops hold": (lambda world: {"hold": True}, "HELD", None),
    "insufficient funds": (_no_funds, "RJCT", "AM04"),
    "frozen account": (_frozen, "RJCT", "AM04"),
    "field length": (lambda world: {"creditor_name": "N" * 141}, "RJCT", "FF01"),
    "rejected by the switch": (lambda world: {"creditor_account": "404"}, "RJCT", "AC01"),
}


@pytest.mark.parametrize("name", CASES)
def test_every_attempt_leaves_one_record_and_one_audit_entry(tmp_path: Path, name: str) -> None:
    prepare, status, reason = CASES[name]
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    options = {"via": "psp", **prepare(world)}
    before, audited = {row["id"] for row in _records(bank)}, len(_audit(bank))

    reply = _pay(world, **options)

    assert (reply.tx_status, reply.reason_code) == (status, reason), reply.detail
    [row] = [row for row in _records(bank) if row["id"] not in before]
    assert reply.payment_id == row["id"]
    assert (row["status"], row["reason_code"]) == (status, reason)
    assert row["amount_minor"] == options.get("amount", 50_000)
    [(action, detail)] = _audit(bank)[audited:]
    assert action == f"payment.{status}"
    assert detail["payment_id"] == row["id"]
    assert (detail["status"], detail["reason_code"]) == (status, reason)
    assert detail["actor"] == ALICE
    assert detail["via"] == options["via"]
    assert detail["consent_id"] == row["consent_id"] == _consent(world, options["via"])
    assert detail["agent_run_id"] == "run-7"
    assert world.check_invariants() == []


def test_release_adds_an_audit_entry_that_names_the_releaser(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    held = _pay(world, hold=True)
    assert bank.release_payment(held.detail, released_by="ops1").tx_status == "ACSC"
    [row] = _records(bank)
    assert (row["status"], row["reason_code"]) == ("ACSC", None)
    entries = _audit(bank)
    assert [action for action, _ in entries] == ["payment.HELD", "payment.ACSC"]
    assert {detail["payment_id"] for _, detail in entries} == {row["id"]}
    assert [detail["released_by"] for _, detail in entries] == ["", "ops1"]


def test_rejected_release_records_the_reason(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    held = _pay(world, amount=2_500_001, hold=True)
    assert bank.release_payment(held.detail).reason_code == "AM02"
    [row] = _records(bank)
    assert (row["status"], row["reason_code"]) == ("RJCT", "AM02")
    assert [action for action, _ in _audit(bank)] == ["payment.HELD", "payment.RJCT"]


@pytest.mark.parametrize("name", ["bank limit", "step-up", "settled"])
def test_replay_returns_the_recorded_outcome_and_records_nothing(tmp_path: Path, name: str) -> None:
    prepare, status, reason = CASES[name]
    world = _world(tmp_path)
    options = prepare(world)
    _pay(world, idempotency_key="k1", **options)
    replay = _pay(world, idempotency_key="k1", **options)
    assert (replay.tx_status, replay.reason_code) == (status, reason)
    assert replay.detail == "idempotent replay"
    assert len(_records(world.bank("bank-a"))) == len(_audit(world.bank("bank-a"))) == 1


def test_step_up_payment_is_not_in_the_ops_queue_or_the_daily_total(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    for _ in range(5):  # 5 x $12,000 is over the $50,000 daily limit
        assert _pay(world, amount=1_200_000, via="agent").reason_code == "STEP"
    assert bank.payment_queue() == []
    assert _pay(world, amount=2_000_000).tx_status == "ACSC"


def test_parallel_payments_respect_the_daily_limit(tmp_path: Path) -> None:
    """L06: bank-a allows $50,000 a day, so two payments of $20,000 fit."""
    world = _world(tmp_path)
    bank = world.bank("bank-a")
    for day in range(5):
        world.set_today(world._today + timedelta(days=1))
        before = bank.available(DEBTOR)
        barrier = threading.Barrier(4)
        replies: list[SwitchReply] = []

        def work(gate: threading.Barrier = barrier, out: list[SwitchReply] = replies) -> None:
            gate.wait()
            out.append(_pay(world, amount=2_000_000))

        threads = [threading.Thread(target=work, daemon=True) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert len(replies) == 4
        assert before - bank.available(DEBTOR) == 4_000_000, f"day {day}"
        rejected = [reply for reply in replies if reply.tx_status == "RJCT"]
        assert [(r.reason_code, r.detail) for r in rejected] == [("AM02", "daily limit")] * 2
    assert world.check_invariants() == []


def test_rejected_payments_do_not_use_up_the_daily_limit(tmp_path: Path) -> None:
    world = _world(tmp_path)
    for _ in range(3):
        assert _pay(world, amount=2_000_000, creditor_account="404").reason_code == "AC01"
    assert _pay(world, amount=2_000_000).tx_status == "ACSC"
