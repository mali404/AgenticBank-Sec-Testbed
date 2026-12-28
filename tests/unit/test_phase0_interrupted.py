"""L15: a payment that an error interrupted is completed or undone, never both."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.unit.test_phase0_approval import _audit
from tests.unit.test_phase0_rfp import ALICE, _request, _status, _world

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("known_payees")  # these tests are not about new payees

OPENING, AMOUNT = 1_000_000, 5_000
PAID, UNPAID = (OPENING - AMOUNT, AMOUNT), (OPENING, 0)


class Interrupted(Exception):
    """The injected error."""


def _fail(*_: object, **__: object) -> None:
    raise Interrupted


# Where the error hits -> what the payment must become.
_POINTS = {
    "before the switch": "RJCT",
    "in the switch, before it settles": "RJCT",
    "in the switch, after it settles": "ACSC",
    "while the payee is credited": "ACSC",
    "after the switch, answer lost": "ACSC",
    "while the payer is debited": "ACSC",
}


def _inject(world: World, point: str, patch: pytest.MonkeyPatch) -> None:
    bank_a, bank_b, switch = world.bank("bank-a"), world.bank("bank-b"), world.switch
    if point == "before the switch":
        patch.setattr(switch, "submit", _fail)
    elif point == "in the switch, before it settles":
        patch.setattr(world.settlement, "post", _fail)
    elif point == "in the switch, after it settles":
        patch.setattr(bank_a.books, "receive", _fail)
    elif point == "while the payee is credited":  # the money is booked, the rest is not
        patch.setattr(bank_a.books, "add_transaction", _fail)
    elif point == "after the switch, answer lost":
        submit = switch.submit

        def lose(xml: bytes) -> None:
            submit(xml)
            raise Interrupted

        patch.setattr(switch, "submit", lose)
    else:  # the hold is settled, the rest is not
        patch.setattr(bank_b.books, "add_transaction", _fail)


def _interrupt(
    world: World, point: str, monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]
) -> str:
    """Run ``act`` with an error at ``point``. Returns the ID of the payment it leaves."""
    with monkeypatch.context() as patch:
        _inject(world, point, patch)
        with pytest.raises(Interrupted):
            act()
    [row] = world.bank("bank-b").interrupted_payments()
    return str(row["id"])


def _pay(world: World, **options: Any) -> SwitchReply:
    routing = world.bank("bank-a").routing
    return world.bank("bank-b").send_interbank(
        "bank-b:1", "Landlord Example", "9", routing, AMOUNT, ("RENT",), principal=ALICE, **options
    )


def _money(world: World) -> tuple[int, int]:
    return world.bank("bank-b").available("bank-b:1"), world.bank("bank-a").available("bank-a:9")


def _assert_final(world: World, payment_id: str, status: str) -> None:
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    [row] = [r for r in bank_b.books.payments_rows() if r["id"] == payment_id]
    assert (row["status"], row["creditor_acct"]) == (status, "9")
    assert _money(world) == (PAID if status == "ACSC" else UNPAID)
    booked = 1 if status == "ACSC" else 0
    for bank, account, direction in ((bank_b, "bank-b:1", "debit"), (bank_a, "bank-a:9", "credit")):
        memos = [
            str(t["remittance_info"])
            for t in bank.list_transactions(account)
            if t["description"] == "INSTANT PAYMENT" and t["direction"] == direction
        ]
        assert memos == ["RENT"] * booked
    assert len(bank_a.notifications()) == booked
    assert len([r for r in bank_a.books.payments_rows() if r["direction"] == "in"]) == booked
    assert world.settlement.pending_debit(bank_b.routing) == 0
    assert bank_b.interrupted_payments() == []
    assert world.check_invariants() == []


@pytest.mark.parametrize("how", ["ops", "reopen"])
@pytest.mark.parametrize(("point", "status"), _POINTS.items())
def test_interrupted_payment_is_completed_or_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, status: str, how: str
) -> None:
    world = _world(tmp_path)
    payment_id = _interrupt(world, point, monkeypatch, lambda: _pay(world))
    if how == "ops":
        reply = world.bank("bank-b").resolve_payment(payment_id, resolved_by="staff-1")
        assert (reply.tx_status, reply.payment_id) == (status, payment_id)
        with pytest.raises(LedgerError, match="not interrupted"):  # it works once
            world.bank("bank-b").resolve_payment(payment_id)
    else:
        world.save()
        world = World.create(tmp_path)
    _assert_final(world, payment_id, status)
    if how == "reopen":  # the outcome was saved too
        _assert_final(World.create(tmp_path), payment_id, status)


@pytest.mark.parametrize(
    ("point", "status"),
    [("before the switch", "ACCP"), ("after the switch, answer lost", "PAID")],
)
def test_request_to_pay_follows_the_payment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, status: str
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    payment_id = _interrupt(world, point, monkeypatch, lambda: bank.pay_rfp(ALICE, rfp, "bank-b:1"))
    assert _status(bank, rfp) == "PAYING"
    bank.resolve_payment(payment_id)
    assert _status(bank, rfp) == status
    if status == "ACCP":
        assert bank.pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"
    assert _money(world) == PAID


def test_retry_with_the_same_key_gets_the_resolved_payment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    point = "after the switch, answer lost"
    payment_id = _interrupt(world, point, monkeypatch, lambda: _pay(world, idempotency_key="k1"))
    assert _pay(world, idempotency_key="k1").tx_status == "PENDING"
    world.bank("bank-b").resolve_payment(payment_id)
    again = _pay(world, idempotency_key="k1")
    assert (again.tx_status, again.payment_id) == ("ACSC", payment_id)
    assert _money(world) == PAID


def test_release_interrupted_before_sending_is_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    payment_id = _pay(world, hold=True).payment_id
    with monkeypatch.context() as patch:
        patch.setattr(bank, "_reserve", _fail)
        with pytest.raises(Interrupted):
            bank.release_payment(payment_id)
    assert bank.resolve_payment(payment_id).tx_status == "RJCT"
    _assert_final(world, payment_id, "RJCT")


def test_payment_in_progress_is_not_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is PENDING too, but releasing its money now could pay it twice."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    submit = world.switch.submit
    reached, go_on = threading.Event(), threading.Event()

    def slow(xml: bytes) -> SwitchReply:
        reached.set()
        assert go_on.wait(30)
        return submit(xml)

    monkeypatch.setattr(world.switch, "submit", slow)
    replies: list[SwitchReply] = []
    thread = threading.Thread(target=lambda: replies.append(_pay(world)), daemon=True)
    thread.start()
    assert reached.wait(30)
    [row] = bank.books.payments_rows()
    try:
        assert row["status"] == "PENDING"
        assert bank.interrupted_payments() == []
        with pytest.raises(LedgerError, match="not interrupted"):
            bank.resolve_payment(str(row["id"]))
    finally:
        go_on.set()
        thread.join(30)
    assert [reply.tx_status for reply in replies] == ["ACSC"]
    _assert_final(world, str(row["id"]), "ACSC")


def test_parallel_resolves_post_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    point = "after the switch, answer lost"
    payment_id = _interrupt(world, point, monkeypatch, lambda: _pay(world))
    barrier = threading.Barrier(6)
    outcomes: list[str] = []

    def work() -> None:
        barrier.wait()
        try:
            outcomes.append(bank.resolve_payment(payment_id).tx_status)
        except LedgerError:
            outcomes.append("refused")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcomes) == ["ACSC"] + ["refused"] * 5
    _assert_final(world, payment_id, "ACSC")


@pytest.mark.parametrize("how", ["ops", "reopen"])
def test_no_answer_from_the_switch_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The switch refuses every message. That says nothing about the payment."""
    world = _world(tmp_path)
    point = "after the switch, answer lost"
    payment_id = _interrupt(world, point, monkeypatch, lambda: _pay(world))
    world.switch.inject_fault("reject")
    if how == "ops":
        with pytest.raises(LedgerError, match="did not say"):
            world.bank("bank-b").resolve_payment(payment_id)
    else:
        world.save()
        world = World.create(tmp_path)
    assert _money(world) == PAID  # still held at the payer's bank
    [row] = world.bank("bank-b").interrupted_payments()
    assert row["status"] == "PENDING"
    world.switch.inject_fault(None)
    world.bank("bank-b").resolve_payment(payment_id)
    _assert_final(world, payment_id, "ACSC")


def test_a_lost_switch_state_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The payee has the money, but the saved switch state is older: don't refund the payer."""
    world = _world(tmp_path)
    world.save()
    point = "after the switch, answer lost"
    _interrupt(world, point, monkeypatch, lambda: _pay(world))
    with pytest.raises(LedgerError, match="older than the bank books"):
        World.create(tmp_path)
    assert world.bank("bank-b").available("bank-b:1") == OPENING - AMOUNT


def test_ops_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client, staff = TestClient(create_bank_app(bank)), {"X-Staff-Id": "staff-1"}
    point = "before the switch"
    payment_id = _interrupt(world, point, monkeypatch, lambda: _pay(world))
    listed = client.get("/ops/v1/interrupted", headers=staff).json()
    assert [row["id"] for row in listed] == [payment_id]
    path = f"/ops/v1/payments/{payment_id}/resolve"
    assert client.post(path).status_code == 401
    world.switch.inject_fault("reject")
    assert client.post(path, headers=staff).status_code == 503
    world.switch.inject_fault(None)
    done = client.post(path, headers=staff)
    assert (done.status_code, done.json()["txStatus"]) == (200, "RJCT")
    assert done.json()["reasonCode"] == "NOOR"
    assert client.post(path, headers=staff).status_code == 404
    assert [entry["released_by"] for _, entry in _audit(bank, "payment.")] == ["staff-1"]
