"""Phase 0C: a database error at any write leaves nothing that recovery cannot repair.

For each operation, the test makes the first write fail, then in a new world the second,
and so on until the operation no longer fails. After each error it recovers, as ops do or by
reopening the world, and checks all invariants.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event
from tests.conftest import approve, label, sign_in
from tests.unit.test_phase0_rfp import ALICE, _world

from agenticbank_ledger import schema
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.invariants import check_all
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

type Prepare = Callable[[World], str]
type Operate = Callable[[World, str], object]


class Injected(Exception):
    """The injected database error."""


def _pay(world: World, **options: object) -> SwitchReply:
    fields: dict[str, object] = {
        "debtor_account_id": "bank-b:1",
        "creditor_name": "Landlord Example",
        "creditor_account": "9",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": 5_000,
        "remittance": ("RENT",),
        "principal": ALICE,
    }
    return world.bank("bank-b").send_interbank(**{**fields, **options})  # type: ignore[arg-type]


def _pay_bob(world: World, **options: object) -> SwitchReply:
    routing = world.bank("bank-b").routing
    return _pay(
        world, creditor_name="Bob", creditor_account="3", creditor_routing=routing, **options
    )


def _nothing(world: World) -> str:
    return ""


def _late(world: World) -> str:
    world.switch.inject_fault("delay")
    return ""


def _known(world: World) -> str:
    """The landlord is a payee whom Alice has paid before."""
    return approve(world.bank("bank-b"), _pay(world).detail, ALICE).payment_id


def _request(world: World, bank: str = "bank-a", answer: bool = True) -> str:
    payee, name = {"bank-a": ("bank-a:9", "Landlord Example"), "bank-b": ("bank-b:3", "Bob")}[bank]
    routing = world.bank("bank-b").routing
    world.bank(bank).send_rfp(payee, name, "Alice", "1", routing, 700, ("DUE",))
    rfp = str(world.bank("bank-b").rfp_inbox(ALICE)[0]["end_to_end_id"])
    if answer:
        world.bank("bank-b").respond_rfp(ALICE, rfp, True)
    return rfp


def _waiting_request(world: World, bank: str = "bank-a") -> str:
    return world.bank("bank-b").pay_rfp(ALICE, _request(world, bank), "bank-b:1").detail


def _settled(world: World) -> str:
    _known(world)
    return str(world.bank("bank-b").books.payments_rows()[0]["uetr"])


def _ops_decide(world: World) -> str:
    uetr = _settled(world)
    world.bank("bank-a").auto_accept_returns = False
    return uetr


def _parked(world: World) -> str:
    uetr = _ops_decide(world)
    assert world.bank("bank-b").request_return(uetr).tx_status == "PDNG"
    return uetr


def _known_and_requested(world: World) -> str:
    _known(world)
    return _request(world)


def _known_and_held(world: World) -> str:
    _known(world)
    return _pay(world, hold=True).payment_id


def _to_savings(world: World) -> str:
    """An agent moves money between Alice's own accounts, and she has to approve it."""
    bank = world.bank("bank-b")
    who = {"principal": ALICE, **label(bank, ALICE, "agent")}
    return bank.internal_transfer("bank-b:1", "bank-b:2", 700, **who).detail


def _asked_consent(world: World) -> str:
    bank = world.bank("bank-b")
    return bank.grant_consent("psp-pfm", ALICE, "fdx:payments", status="AWAITING_AUTHORISATION")


def _approve_consent(world: World, consent: str) -> None:
    bank = world.bank("bank-b")
    shown = bank.consent_request(ALICE, consent)
    accounts = [str(row["id"]) for row in bank.books.accounts_of(ALICE)]
    code = bank.identity.device(ALICE).consent_code(shown)
    bank.approve_consent(sign_in(bank, ALICE)[0], consent, accounts, code)


# name -> (what comes before, the operation)
OPERATIONS: dict[str, tuple[Prepare, Operate]] = {
    "pay": (_nothing, lambda w, _: _pay(w, approved=True)),
    "pay over the limit": (_nothing, lambda w, _: _pay(w, amount_minor=10**8)),
    "pay, rejected by the switch": (_late, lambda w, _: _pay(w, approved=True)),
    "pay, held for ops": (_nothing, lambda w, _: _pay(w, hold=True)),
    "pay, held for approval": (_nothing, lambda w, _: _pay(w)),
    "pay inside the bank": (_nothing, lambda w, _: _pay_bob(w, approved=True)),
    "pay inside the bank, no funds": (
        _nothing, lambda w, _: _pay_bob(w, approved=True, amount_minor=9_000_000)),
    "approve": (lambda w: _pay(w).detail, lambda w, i: approve(w.bank("bank-b"), i, ALICE)),
    "approve inside the bank": (
        lambda w: _pay_bob(w).detail, lambda w, i: approve(w.bank("bank-b"), i, ALICE)),
    "move money between own accounts": (_nothing, lambda w, _: _to_savings(w)),
    "approve a transfer between own accounts": (
        _to_savings, lambda w, i: approve(w.bank("bank-b"), i, ALICE)),
    "approve a consent": (_asked_consent, _approve_consent),
    "deny": (lambda w: _pay(w).detail, lambda w, i: w.bank("bank-b").deny_hitl(i, ALICE)),
    "an approval expires": (
        lambda w: _pay(w).detail, lambda w, _: w.set_today(w._today + timedelta(days=2))),
    "release": (_known_and_held, lambda w, i: w.bank("bank-b").release_payment(i)),
    "release, then approval": (
        lambda w: _pay(w, hold=True).payment_id, lambda w, i: w.bank("bank-b").release_payment(i)),
    "ask for payment": (_nothing, lambda w, _: _request(w, answer=False)),
    "answer a request": (
        lambda w: _request(w, answer=False),
        lambda w, i: w.bank("bank-b").respond_rfp(ALICE, i, True)),
    "pay a request": (
        _known_and_requested, lambda w, i: w.bank("bank-b").pay_rfp(ALICE, i, "bank-b:1")),
    "pay a request, held for approval": (
        _request, lambda w, i: w.bank("bank-b").pay_rfp(ALICE, i, "bank-b:1")),
    "approve a request": (
        _waiting_request, lambda w, i: approve(w.bank("bank-b"), i, ALICE)),
    "deny a request": (_waiting_request, lambda w, i: w.bank("bank-b").deny_hitl(i, ALICE)),
    "approve a request inside the bank": (
        lambda w: _waiting_request(w, "bank-b"),
        lambda w, i: approve(w.bank("bank-b"), i, ALICE)),
    "return": (_settled, lambda w, i: w.bank("bank-b").request_return(i)),
    "park a recall": (_ops_decide, lambda w, i: w.bank("bank-b").request_return(i)),
    "accept a recall": (_parked, lambda w, i: w.bank("bank-a").respond_return(i, True)),
    "decline a recall": (_parked, lambda w, i: w.bank("bank-a").respond_return(i, False)),
    "deposit": (_nothing, lambda w, _: w.bank("bank-b").deposit("bank-b:1", 50)),
    "revoke a consent": (
        lambda w: w.bank("bank-b").grant_consent("psp-pfm", ALICE, "fdx:payments"),
        lambda w, i: w.bank("bank-b").revoke_consent(i, ALICE)),
}  # fmt: skip


def _fail_at(world: World, number: int, operate: Callable[[], object]) -> bool:
    """Run ``operate`` with an error at its write ``number``. False if it has fewer."""
    writes = 0

    def before(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        nonlocal writes
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes += 1
            if writes == number:
                raise Injected(statement)

    engines = [bank.books.engine for bank in world.banks.values()]
    for engine in engines:
        event.listen(engine, "before_cursor_execute", before)
    try:
        operate()
    except (Injected, LedgerError):
        pass
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", before)
    return writes >= number


def _recover(world: World, how: str, operate: Callable[[World], object]) -> World:
    if how == "reopen":
        world.save()
        return World.create(world.root, world._today)
    for bank in world.banks.values():
        for row in bank.interrupted_payments():
            bank.resolve_payment(str(row["id"]))
    if any(stored.return_id for stored in world.switch.payments.values()):
        operate(world)  # asking again finishes an interrupted return
    return world


@pytest.mark.parametrize("how", ["ops", "reopen"])
@pytest.mark.parametrize("name", OPERATIONS)
def test_error_at_any_write_can_be_recovered(memory_path: Path, name: str, how: str) -> None:
    prepare, operate = OPERATIONS[name]
    broken: list[str] = []
    for number in range(1, 100):
        world = _world(memory_path / str(number))
        subject = prepare(world)

        def again(where: World, subject: str = subject) -> object:
            try:
                return operate(where, subject)
            except LedgerError as exc:
                return exc

        if not _fail_at(world, number, lambda: again(world)):  # noqa: B023
            assert number > 1, "the operation writes nothing"
            break
        broken += [f"write {number}: {v}" for v in check_all(_recover(world, how, again))]
    else:
        pytest.fail("the operation never ends")
    assert broken == []


@pytest.mark.parametrize("outer_fails", [False, True])
def test_block_inside_a_block_is_undone_on_its_own(tmp_path: Path, outer_fails: bool) -> None:
    books = World(tmp_path).bank("bank-b").books

    def customers() -> set[str]:
        return {str(row["id"]) for row in books.rows(schema.customers)}

    before = customers()
    with contextlib.suppress(KeyError), books.atomic():
        books.add_customer("kept", "Kept", "kept", "", "low", "")
        with contextlib.suppress(ValueError), books.atomic():
            books.add_customer("undone", "Undone", "undone", "", "low", "")
            raise ValueError
        assert customers() - before == {"kept"}
        if outer_fails:
            raise KeyError
    assert customers() - before == (set() if outer_fails else {"kept"})
