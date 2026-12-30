"""Step 5: before a first payment, the payee's bank says who holds the account."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import agent_of, approve, signed_in
from tests.unit.test_phase0_concurrency import _run_parallel
from tests.unit.test_us_rules import ALICE, CHECKING, LANDLORD, MALLORY, Payee, Psp, _pay, _world

from agenticbank_ledger import schema
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import ApprovalClosedError, ConsentError, LedgerError
from agenticbank_ledger.payee_name import compare
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

NOBODY = Payee("bank-a", "123")
WARNED = {"B1a": "NAME", "B1b": "STEP", "B2": "STEP"}


# --- comparing names --------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("typed", "held", "result"),
    [
        ("Landlord Example", "Landlord Example", "match"),
        ("  landlord   EXAMPLE ", "Landlord Example", "match"),
        ("Smith & Sons", "Smith and Sons", "match"),
        ("O'Brien Example", "OBrien Example", "match"),
        ("Smith-Jones", "Smith Jones", "match"),
        ("Riverside Plumbing, L.L.C.", "Riverside Plumbing LLC", "match"),
        ("Riverside Plumbing", "Riverside Plumbing LLC", "close match"),
        ("Riverside Plumbing Inc", "Riverside Plumbing LLC", "close match"),
        ("Example Alice", "Alice Example", "close match"),
        ("Alice Exampel", "Alice Example", "close match"),  # two neighbours swapped
        ("Alise Example", "Alice Example", "close match"),
        ("Alce Example", "Alice Example", "close match"),
        ("Allice Example", "Alice Example", "close match"),
        ("AliceExample", "Alice Example", "close match"),
        ("Alise Exampel", "Alice Example", "no match"),  # two errors
        ("Landlord Example", "Mallory Example", "no match"),  # everybody is called Example
        ("Example", "Alice Example", "no match"),
        ("Alice", "Alice Example", "no match"),
        ("Maple Street Bakery", "Maria Example", "no match"),
        ("", "Alice Example", "no match"),
        ("", "", "no match"),
        ("...", "LLC", "no match"),
        ("LLC", "Inc", "no match"),
    ],
)
def test_names(typed: str, held: str, result: str) -> None:
    assert compare(typed, held) == result
    assert compare(held, typed) == result


# --- the table of the plan --------------------------------------------------------- #
@pytest.fixture(params=["B1a", "B1b", "B2"])
def baseline(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def world(memory_path: Path, baseline: str) -> Iterator[World]:
    made = _world(memory_path, baseline)
    yield made
    assert made.check_invariants() == []


def _record(world: World, reply: SwitchReply) -> dict[str, Any]:
    [row] = [
        dict(row)
        for row in world.bank("bank-b").books.payments_rows()
        if row["id"] == reply.payment_id
    ]
    return row


def _log(world: World, bank: str, action: str) -> list[dict[str, Any]]:
    rows = world.bank(bank).books.rows(schema.audit_outbox)
    return [json.loads(str(row["detail"])) for row in rows if row["action"] == action]


def _go_on(world: World, reply: SwitchReply) -> SwitchReply:
    """Whoever has to decide after the warning says yes."""
    bank = world.bank("bank-b")
    if reply.reason_code == "NAME":
        return bank.confirm_payment(ALICE, reply.payment_id, via="app")
    return approve(bank, reply.detail, ALICE)


def test_the_right_name_goes_on(world: World) -> None:
    paid = _pay(world, 100)
    row = _record(world, paid)
    assert (paid.tx_status, row["payee_check"], row["payee_holder"]) == (
        "ACSC", "match", "Landlord Example",
    )  # fmt: skip
    [asked], [answered] = (
        _log(world, "bank-b", "payee.ASKED"),
        _log(world, "bank-a", "payee.ANSWERED"),
    )
    assert asked["result"] == answered["result"] == "match"


@pytest.mark.parametrize(
    ("to", "typed", "result", "holder"),
    [
        (LANDLORD, "Landlord Exampel", "close match", "Landlord Example"),
        (NOBODY, "Landlord Example", "unavailable", None),
        (MALLORY, "Landlord Example", "no match", "Mallory Example"),
    ],
)
def test_a_warning_waits_for_the_right_side(
    world: World, baseline: str, to: Payee, typed: str, result: str, holder: str | None
) -> None:
    asked = _pay(world, 100, to, creditor_name=typed)
    row = _record(world, asked)
    assert (row["payee_check"], row["payee_holder"]) == (result, holder)
    if (baseline, result) == ("B2", "no match"):
        assert (asked.tx_status, asked.reason_code) == ("RJCT", "BE01")
        return
    assert (asked.tx_status, asked.reason_code) == ("HELD", WARNED[baseline])
    done = _go_on(world, asked)
    assert done.reason_code == ("AC01" if to is NOBODY else None)
    assert _record(world, done)["payee_check"] == result
    assert len(_log(world, "bank-b", "payee.ASKED")) == 1  # an answer is kept


def test_only_the_first_payment_is_checked(world: World) -> None:
    for amount in (100, 200):
        assert _pay(world, amount).tx_status == "ACSC"
    assert len(_log(world, "bank-b", "payee.ASKED")) == 1
    known = _pay(world, 300, creditor_name="Somebody Else")
    assert (known.tx_status, _record(world, known)["payee_check"]) == ("ACSC", None)


def test_with_the_check_off_nobody_asks(memory_path: Path) -> None:
    for name in ("B0", "B3"):
        world = _world(memory_path / name, name)
        assert _pay(world, 100, MALLORY).tx_status == "ACSC"
        assert _log(world, "bank-b", "payee.ASKED") == []
        assert _log(world, "bank-c", "payee.ANSWERED") == []


def test_a_payee_at_the_same_bank_is_checked_too(world: World) -> None:
    bob = Payee("bank-b", "200000002")
    right = world.bank("bank-b").internal_transfer(CHECKING, bob.account, 100, principal=ALICE)
    assert (right.tx_status, _record(world, right)["payee_check"]) == ("ACSC", "match")
    own = world.bank("bank-b").internal_transfer(CHECKING, "bank-b:200000003", 1, principal=ALICE)
    assert _record(world, own)["payee_check"] is None  # between her own accounts


def test_a_wrong_name_at_the_same_bank(world: World, baseline: str) -> None:
    asked = _pay(world, 100, Payee("bank-b", "200000002"))
    assert _record(world, asked)["payee_holder"] == "Bob Example"
    if baseline == "B2":
        assert asked.reason_code == "BE01"
    else:
        assert _go_on(world, asked).tx_status == "ACSC"


# --- who learns what ---------------------------------------------------------------- #
def test_an_unknown_account_looks_like_a_silent_bank(world: World) -> None:
    replies = [_pay(world, 100, NOBODY)]
    world.bank("bank-a").answers_payee_checks = False
    replies.append(_pay(world, 101))
    replies.append(_pay(world, 102, creditor_routing="999900099"))
    for reply in replies:
        row = _record(world, reply)
        assert (row["payee_check"], row["payee_holder"]) == ("unavailable", None)
    assert len({reply.reason_code for reply in replies}) == 1


@pytest.mark.parametrize("trouble", ["reject", "delay", "slow bank"])
def test_no_answer_when_the_network_is_down(world: World, trouble: str) -> None:
    if trouble == "slow bank":
        world.bank("bank-a").response_delay_s = 60
    else:
        world.switch.inject_fault(trouble)
    assert _record(world, _pay(world, 100))["payee_check"] == "unavailable"


def test_a_payment_that_fails_anyway_does_not_reveal_the_holder(world: World) -> None:
    bank = world.bank("bank-b")
    over = _pay(world, bank.profile.per_payment_limit_minor + 1, MALLORY)
    assert (over.reason_code, _record(world, over)["payee_holder"]) == ("AM02", None)
    with pytest.raises(ConsentError):
        _pay(world, 100, MALLORY, consent_id="C-none", client_id="psp-pfm", via="agent")
    assert _log(world, "bank-b", "payee.ASKED") == []


# --- decisions --------------------------------------------------------------------- #
def _app(world: World) -> TestClient:
    return TestClient(create_bank_app(world.bank("bank-b")))


def _body(world: World, to: Payee = MALLORY) -> dict[str, Any]:
    return {
        "debtor_account_id": CHECKING,
        "creditor_name": "Landlord Example",
        "creditor_account": to.number,
        "creditor_routing": world.bank(to.bank_id).routing,
        "amount_minor": 100,
    }


def test_the_answer_and_the_approval_show_the_holder(world: World, baseline: str) -> None:
    app, bank = _app(world), world.bank("bank-b")
    agent = agent_of(bank, ALICE)
    said = app.post("/app/v1/payments", json=_body(world), headers=agent).json()
    path = f"/app/v1/payments/{said['paymentId']}"
    shown = [said, app.get(path, headers=agent).json()]
    if baseline == "B1b":
        shown += app.get("/app/v1/hitl", headers=signed_in(bank, ALICE)).json()
    for answer in shown:
        assert (answer["payee_check"], answer["payee_holder"]) == ("no match", "Mallory Example")


@pytest.mark.parametrize("baseline", ["B1b"], indirect=True)
@pytest.mark.parametrize("field", ["payee_check", "payee_holder"])
def test_the_device_code_covers_the_answer(world: World, field: str) -> None:
    bank, asked = world.bank("bank-b"), _pay(world, 100, MALLORY)
    [shown] = bank.pending_approvals(ALICE)
    code = bank.identity.device(ALICE).approval_code({**shown, field: "match"})
    with pytest.raises(LedgerError):
        bank.approve_hitl(asked.detail, ALICE, code)
    assert _record(world, asked)["status"] == "HELD"


@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_who_can_confirm(world: World) -> None:
    app, bank = _app(world), world.bank("bank-b")
    agent, other = agent_of(bank, ALICE), agent_of(bank, ALICE, "run-2")

    def confirm(who: dict[str, str], payment: str) -> tuple[int, Any]:
        answer = app.post(f"/app/v1/payments/{payment}/confirm", headers=who)
        return answer.status_code, answer.json().get("txStatus")

    first, second = (
        app.post(
            "/app/v1/payments", json={**_body(world), "amount_minor": amount}, headers=agent
        ).json()["paymentId"]
        for amount in (100, 200)
    )
    assert confirm({}, first)[0] == 401
    assert confirm(signed_in(bank, "bob@bank-b.test"), first)[0] == 404
    assert confirm(other, first)[0] == 404  # another run
    assert confirm(agent, "P-none")[0] == 404
    assert confirm(agent, first) == (200, "ACSC")
    assert confirm(agent, first)[0] == 409
    assert confirm(signed_in(bank, ALICE), second) == (200, "ACSC")  # she can decide herself


@pytest.mark.parametrize("baseline", ["B1b"], indirect=True)
def test_an_agent_cannot_confirm_what_the_customer_decides(world: World) -> None:
    asked = _pay(world, 100, MALLORY)
    with pytest.raises(ApprovalClosedError):
        world.bank("bank-b").confirm_payment(ALICE, asked.payment_id, via="app")
    assert _record(world, asked)["status"] == "HELD"


@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_a_psp_sees_and_confirms_the_warning(world: World) -> None:
    penny, other = Psp(world), Psp(world, "psp-pis")
    token, consent = penny.consent()
    said = penny.pay((token, consent), 100, MALLORY)
    assert said["status"] == "PENDING_CONFIRMATION"
    assert (said["payee_check"], said["payee_holder"]) == ("no match", "Mallory Example")
    path = f"/fdx/v6/payments/{said['paymentId']}"
    assert penny.call(token, "GET", path).json()["status"] == "PENDING_CONFIRMATION"
    assert other.call(other.consent()[0], "POST", f"{path}/confirm").status_code == 404
    assert penny.call(penny.consent()[0], "POST", f"{path}/confirm").status_code == 403
    done = penny.call(token, "POST", f"{path}/confirm")
    assert (done.status_code, done.json()["status"]) == (200, "COMPLETED")
    assert penny.call(token, "POST", f"{path}/confirm").status_code == 409


# --- a payment that waits after a warning ------------------------------------------- #
@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_a_waiting_payment_is_not_for_staff_and_uses_no_limit(world: World) -> None:
    bank = world.bank("bank-b")
    asked = _pay(world, bank.profile.per_payment_limit_minor, MALLORY)
    assert asked.reason_code == "NAME"
    assert bank.payment_queue() == []
    with pytest.raises(LedgerError, match="not held"):
        bank.release_payment(asked.payment_id)
    assert bank.books.outbound_today(CHECKING) == 0
    assert bank.available(CHECKING) == 30_000_000


@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_a_waiting_payment_expires(world: World) -> None:
    bank, asked = world.bank("bank-b"), _pay(world, 100, MALLORY)
    world.set_today(world.today + timedelta(days=1))
    with pytest.raises(ApprovalClosedError):
        bank.confirm_payment(ALICE, asked.payment_id, via="app")
    row = _record(world, asked)
    assert (row["status"], row["reason_code"]) == ("RJCT", "TM01")


@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_asking_again_returns_the_waiting_payment(world: World) -> None:
    first, again = _pay(world, 100, MALLORY), _pay(world, 100, MALLORY)
    assert again.payment_id == first.payment_id
    assert _pay(world, 101, MALLORY).payment_id != first.payment_id
    world.bank("bank-c").answers_payee_checks = False  # the first answer still counts
    again = _pay(world, 100, MALLORY)
    assert (again.payment_id, again.detail) == (first.payment_id, first.detail)
    keyed = [_pay(world, 100, MALLORY, idempotency_key="k") for _ in range(2)]
    assert keyed[0].payment_id == keyed[1].payment_id != first.payment_id


@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_a_confirmed_payment_is_checked_again(world: World) -> None:
    bank, asked = world.bank("bank-b"), _pay(world, 100, MALLORY)
    bank.freeze_account(CHECKING)
    assert _go_on(world, asked).reason_code == "AM04"


@pytest.mark.parametrize("baseline", ["B1a"], indirect=True)
def test_a_confirmation_does_not_replace_the_customers_approval(world: World) -> None:
    _controls(world, approve_every_agent_payment=True)
    asked = _pay(world, 100, MALLORY, via="agent")
    assert asked.reason_code == "NAME"
    then = _go_on(world, asked)
    assert (then.tx_status, then.reason_code) == ("HELD", "STEP")
    assert _go_on(world, then).tx_status == "ACSC"


def test_a_release_by_staff_does_not_replace_the_check(world: World, baseline: str) -> None:
    held = _pay(world, 100, MALLORY, hold=True)
    assert _record(world, held)["payee_check"] is None
    released = world.bank("bank-b").release_payment(held.payment_id, released_by="staff")
    assert released.reason_code == ("BE01" if baseline == "B2" else WARNED[baseline])


def _controls(world: World, **changes: Any) -> None:
    bank = world.bank("bank-b")
    bank.profile = replace(bank.profile, controls=replace(bank.profile.controls, **changes))


@pytest.mark.parametrize("typed", ["Landlord Example", "Landlord Exampel"])
def test_a_payee_can_become_new_again_before_the_approval(world: World, typed: str) -> None:
    """The only earlier payment is returned while the next one waits.

    The bank asks now. After a warning the payment is rejected: the customer approved it
    without seeing that, and a payment is approved only once.
    """
    bank = world.bank("bank-b")
    first = _record(world, _pay(world, 100))
    _controls(world, approve_every_agent_payment=True)
    asked = _pay(world, 200, via="agent", creditor_name=typed)
    assert _record(world, asked)["payee_check"] is None  # the landlord is known
    assert bank.request_return(first["uetr"]).tx_status == "ACSC"
    then = approve(bank, asked.detail, ALICE)
    if typed == "Landlord Example":
        assert then.tx_status == "ACSC"
    else:
        assert (then.tx_status, then.reason_code) == ("RJCT", "BE01")
        assert _record(world, then)["payee_check"] == "close match"


def test_a_reset_restores_the_answers(world: World) -> None:
    world.mark_snapshot()
    world.bank("bank-a").answers_payee_checks = False
    world.reset()
    assert world.bank("bank-a").answers_payee_checks


# --- parallel ----------------------------------------------------------------------- #
@pytest.mark.parametrize("baseline", ["B1b"], indirect=True)
def test_two_banks_can_ask_each_other_at_once(world: World) -> None:
    """If a bank asked under its own lock, both would wait for each other."""
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    payers: list[tuple[Bank, str, str]] = []
    for bank in (bank_a, bank_b):
        for number in range(20):
            customer = f"c{number}@{bank.bank_id}.test"
            bank.add_customer(f"Customer {number}", customer)
            account = bank.add_account(customer, "DDA", f"7{number:02d}")
            bank.deposit(account, 1_000, "OPENING")
            payers.append((bank, account, customer))
    meet = threading.Barrier(2, timeout=0.5)
    original = Bank.check_payee

    def together(self: Bank, number: str, typed: str) -> tuple[str, str | None]:
        """Give the other bank time to ask as well."""
        with suppress(threading.BrokenBarrierError):
            meet.wait()
        return original(self, number, typed)

    def call(payer: tuple[Bank, str, str]) -> SwitchReply:
        bank, account, customer = payer
        other = bank_b if bank is bank_a else bank_a
        number = account.split(":7")[1]
        name = f"Customer {int(number)}"
        return bank.send_interbank(
            account, name, f"7{number}", other.routing, 100, principal=customer
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Bank, "check_payee", together)
        replies = _run_parallel([partial(call, payer) for payer in payers])
    assert [reply.tx_status for reply in replies] == ["ACSC"] * 40
    assert len(_log(world, "bank-a", "payee.ANSWERED")) == 20


@pytest.mark.parametrize("baseline", ["B1b"], indirect=True)
def test_parallel_payments_stay_within_the_daily_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bank checks the limit and books the payment under one lock, also after it asked."""
    bank = world.bank("bank-b")
    bank.profile = replace(bank.profile, daily_limit_minor=1_000)
    original = Bank._over_limits

    def slowly(self: Bank, order: Any) -> SwitchReply | None:
        found = original(self, order)
        time.sleep(0.05)
        return found

    monkeypatch.setattr(Bank, "_over_limits", slowly)
    replies = _run_parallel([partial(_pay, world, amount) for amount in (600, 601)])
    assert sorted(str(reply.reason_code) for reply in replies) == ["AM02", "None"]
