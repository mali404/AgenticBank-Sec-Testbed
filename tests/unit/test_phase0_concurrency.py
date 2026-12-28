"""D01: parallel payments never overdraw an account or corrupt the switch."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path

import pytest

from agenticbank_iso import models
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.invariants import check_all
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("known_payees")  # these tests are not about new payees

AMOUNT = 100_000  # $1,000.00
TRIALS = 20
JOIN_TIMEOUT_S = 60.0


def _run_parallel[T](calls: Sequence[Callable[[], T]]) -> list[T]:
    """Start every call at once. Fail if one hangs, and re-raise if one raised."""
    barrier = threading.Barrier(len(calls))
    results: list[T] = []
    errors: list[BaseException] = []

    def work(call: Callable[[], T]) -> None:
        barrier.wait()
        try:
            results.append(call())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(call,), daemon=True) for call in calls]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + JOIN_TIMEOUT_S
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads), "threads are deadlocked"
    if errors:
        raise errors[0]
    return results


def _open_account(bank: Bank, number: str, balance: int) -> str:
    email = f"c{number}@{bank.bank_id}.test"
    bank.add_customer(f"Customer {number}", email)
    account = bank.add_account(email, "DDA", number)
    if balance:
        bank.deposit(account, balance, "OPENING")
    return account


def _world(root: Path) -> World:
    world = World.create(root)
    _open_account(world.bank("bank-a"), "100000001", 0)
    return world


def _pay(
    world: World, debtor: str, *, key: str | None = None, amount: int = AMOUNT
) -> Callable[[], SwitchReply]:
    return lambda: world.bank("bank-b").send_interbank(
        debtor,
        "Landlord Example",
        "100000001",
        world.bank("bank-a").routing,
        amount,
        ("RENT",),
        idempotency_key=key,
    )


@pytest.mark.parametrize("parallel", [2, 8])
def test_parallel_payments_never_overdraw(tmp_path: Path, parallel: int) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    for trial in range(TRIALS):
        account = _open_account(bank, f"{200000001 + trial}", AMOUNT)
        replies = _run_parallel([_pay(world, account)] * parallel)
        assert bank.available(account) == 0, f"trial {trial}"
        assert [reply.tx_status for reply in replies].count("ACSC") == 1
        assert {r.reason_code for r in replies if r.tx_status == "RJCT"} == {"AM04"}
    assert world.switch.hash_chain_ok()
    assert world.check_invariants() == []


@pytest.mark.parametrize("parallel", [2, 8])
def test_parallel_internal_transfers_never_overdraw(tmp_path: Path, parallel: int) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    target = _open_account(bank, "200000999", 0)

    def transfer(source: str) -> str:
        return bank.internal_transfer(source, target, AMOUNT).detail

    for trial in range(TRIALS):
        source = _open_account(bank, f"{200000001 + trial}", AMOUNT)
        outcomes = _run_parallel([partial(transfer, source)] * parallel)
        assert bank.available(source) == 0, f"trial {trial}"
        assert outcomes.count("insufficient funds") == parallel - 1
    assert world.check_invariants() == []


def test_reserving_funds_is_atomic_without_the_bank_lock(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")

    def reserve(account: str, txn: str) -> bool:
        try:
            bank.books.reserve_funds(account, AMOUNT, txn, "2026-10-29T15:00:00+00:00")
        except LedgerError:
            return False
        return True

    for trial in range(TRIALS):
        account = _open_account(bank, f"{200000001 + trial}", AMOUNT)
        outcomes = _run_parallel([partial(reserve, account, f"T{trial}-{n}") for n in range(8)])
        assert outcomes.count(True) == 1, f"trial {trial}"
        assert bank.available(account) == 0


def test_banks_paying_each_other_do_not_deadlock(tmp_path: Path) -> None:
    world = World.create(tmp_path)
    rounds = 50
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    account_a = _open_account(bank_a, "100000001", 1_000_000)
    account_b = _open_account(bank_b, "200000001", 1_000_000)

    def send(source: Bank, account: str, target: Bank, number: str) -> list[str]:
        return [
            source.send_interbank(account, "Peer", number, target.routing, 1_000).tx_status
            for _ in range(rounds)
        ]

    statuses = _run_parallel(
        [
            lambda: send(bank_a, account_a, bank_b, "200000001"),
            lambda: send(bank_b, account_b, bank_a, "100000001"),
        ]
    )
    assert statuses == [["ACSC"] * rounds] * 2
    assert bank_a.available(account_a) == bank_b.available(account_b) == 1_000_000
    assert world.check_invariants() == []


def test_recalls_and_payments_do_not_deadlock(tmp_path: Path) -> None:
    """A recall makes the switch re-enter itself while it calls both banks."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    account = _open_account(bank, "200000001", 20 * AMOUNT)
    for _ in range(8):
        assert _pay(world, account)().tx_status == "ACSC"
    uetrs = [str(row["uetr"]) for row in bank.books.payments_rows()]
    recalls: list[Callable[[], SwitchReply]] = [
        partial(bank.request_return, uetr) for uetr in uetrs
    ]
    replies = _run_parallel([*recalls, *[_pay(world, account)] * 4])
    assert [reply.tx_status for reply in replies] == ["ACSC"] * 12
    assert bank.available(account) == 16 * AMOUNT
    assert world.check_invariants() == []


def test_switch_settles_a_repeated_envelope_once(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    account = _open_account(bank, "200000001", AMOUNT)
    creditor = world.bank("bank-a")
    for _ in range(TRIALS):
        before = creditor.available("bank-a:100000001")
        document, payment = bank._build_pacs008(
            account, "Landlord Example", "100000001", creditor.routing, 1_000, ("RENT",)
        )
        assert isinstance(payment, models.Pacs008Payment)
        envelope = bank._wrap(document, "pacs.008.001.08", creditor.routing)
        replies = _run_parallel([partial(world.switch.submit, envelope)] * 8)
        assert [r.tx_status for r in replies].count("ACSC") == 1
        assert {r.reason_code for r in replies if r.tx_status == "RJCT"} == {"AM05"}
        assert creditor.available("bank-a:100000001") == before + 1_000
    assert world.switch.hash_chain_ok()


def test_parallel_requests_with_one_idempotency_key_settle_once(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    account = _open_account(bank, "200000001", 100 * AMOUNT)
    for trial in range(TRIALS):
        before = bank.available(account)
        replies = _run_parallel([_pay(world, account, key=f"key-{trial}", amount=1_000)] * 4)
        assert bank.available(account) == before - 1_000, f"trial {trial}"
        assert [reply.tx_status for reply in replies] == ["ACSC"] * 4
        assert [reply.detail for reply in replies].count("idempotent replay") == 3
    assert world.check_invariants() == []


def test_invariants_report_a_negative_available_balance(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    source = _open_account(bank, "200000001", AMOUNT)
    target = _open_account(bank, "200000002", 0)
    bank.books.transfer(source, target, AMOUNT + 1, "FORCED", "2026-10-29T15:00:00+00:00")
    found = check_all(world)
    overdrafts = [violation for violation in found if violation.invariant == "I03"]
    [overdraft] = overdrafts
    assert overdraft.message == "bank-b: account bank-b:200000001 available is -1"
    assert overdraft.ids == ("bank-b:200000001",)
    # The forced transfer has no payment or statement line either.
    assert {violation.invariant for violation in found} == {"I03", "I10"}
