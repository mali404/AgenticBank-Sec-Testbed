"""D10: a request to pay is bound to its payer, payee and amount, and is paid once."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from tests.conftest import approve, signed_in

from agenticbank_iso import builders, models
from agenticbank_iso.usage_rules import UsageRuleValidator
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

ALICE, BOB, LANDLORD = "alice@bank-b.test", "bob@bank-b.test", "landlord@bank-a.test"
OPENING, AMOUNT = 1_000_000, 5_000


def _world(root: Path) -> World:
    world = World.create(root)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    bank_a.add_customer("Landlord Example", LANDLORD)
    bank_a.add_account(LANDLORD, "DDA", "9")
    bank_b.add_customer("Alice Example", ALICE)
    bank_b.add_customer("Bob Example", BOB)
    for number, who in (("1", ALICE), ("2", ALICE), ("3", BOB)):
        bank_b.deposit(bank_b.add_account(who, "DDA", number), OPENING, "OPENING")
    return world


def _send(world: World, **changes: Any) -> SwitchReply:
    fields: dict[str, Any] = {
        "creditor_account_id": "bank-a:9",
        "creditor_name": "Landlord Example",
        "debtor_name": "Alice Example",
        "debtor_account": "1",
        "debtor_routing": world.bank("bank-b").routing,
        "amount_minor": AMOUNT,
        "remittance": ("RENT",),
    }
    return world.bank("bank-a").send_rfp(**{**fields, **changes})


def _request(world: World, *, accept: bool | None = True, **changes: Any) -> str:
    """The landlord asks Alice for money, and she may answer."""
    bank = world.bank("bank-b")
    known = {str(row["end_to_end_id"]) for row in bank.rfp_inbox(ALICE)}
    assert _send(world, **changes).tx_status == "ACSC"
    [rfp] = [
        str(row["end_to_end_id"])
        for row in bank.rfp_inbox(ALICE)
        if row["end_to_end_id"] not in known
    ]
    if accept is not None:
        assert bank.respond_rfp(ALICE, rfp, accept).tx_status == "ACSC"
    return rfp


def _status(bank: Bank, rfp: str) -> str:
    [status] = [str(r["status"]) for r in bank.books.rfp_rows() if r["end_to_end_id"] == rfp]
    return status


def _refused(world: World, rfp: str, why: str) -> None:
    before = _money(world)
    with pytest.raises(LedgerError, match=why):
        world.bank("bank-b").pay_rfp(ALICE, rfp, "bank-b:1")
    assert _money(world) == before


def _money(world: World) -> tuple[int, int]:
    return world.bank("bank-b").available("bank-b:1"), world.bank("bank-a").available("bank-a:9")


PAID_ONCE = (OPENING - AMOUNT, AMOUNT)
UNPAID = (OPENING, 0)


# --- paying ----------------------------------------------------------------------- #
@pytest.mark.usefixtures("known_payees")
def test_accepted_request_is_paid_once_with_its_own_terms(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    reply = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert reply.tx_status == "ACSC"
    [row] = bank.books.payments_rows()
    assert (row["id"], row["rfp_id"]) == (reply.payment_id, rfp)
    assert (row["creditor_name"], row["creditor_acct"]) == ("Landlord Example", "9")
    assert (row["creditor_routing"], row["amount_minor"]) == (world.bank("bank-a").routing, AMOUNT)
    assert row["initiated_by_principal"] == ALICE
    _refused(world, rfp, "paid")
    assert (_status(bank, rfp), _money(world)) == ("PAID", PAID_ONCE)
    assert bank.rfp_inbox(ALICE) == []
    assert world.check_invariants() == []


@pytest.mark.usefixtures("known_payees")
def test_request_must_be_accepted_before_it_is_paid(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world, accept=None)
    _refused(world, rfp, "accept")
    bank.respond_rfp(ALICE, rfp, True)
    assert bank.pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"
    assert _money(world) == PAID_ONCE


@pytest.mark.usefixtures("known_payees")
def test_rejected_request_cannot_be_paid_or_accepted(tmp_path: Path) -> None:
    world = _world(tmp_path)
    rfp = _request(world, accept=False)
    _refused(world, rfp, "rejected")
    with pytest.raises(LedgerError, match="rejected"):
        world.bank("bank-b").respond_rfp(ALICE, rfp, True)
    _refused(world, rfp, "rejected")
    assert _money(world) == UNPAID


@pytest.mark.usefixtures("known_payees")
def test_parallel_payments_pay_the_request_once(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    barrier = threading.Barrier(8)
    outcomes: list[str] = []

    def work() -> None:
        barrier.wait()
        try:
            outcomes.append(bank.pay_rfp(ALICE, rfp, "bank-b:1").tx_status)
        except LedgerError:
            outcomes.append("refused")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcomes) == ["ACSC"] + ["refused"] * 7
    assert _money(world) == PAID_ONCE


@pytest.mark.usefixtures("known_payees")
def test_request_can_be_paid_again_after_a_failed_payment(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world, amount_minor=OPENING + 1)
    assert bank.pay_rfp(ALICE, rfp, "bank-b:1").reason_code == "AM04"
    assert _status(bank, rfp) == "ACCP"
    bank.deposit("bank-b:1", 1)
    assert bank.pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"


@pytest.mark.usefixtures("known_payees")
@pytest.mark.parametrize(("step", "after"), [("_wrap", "ACCP"), ("_switch", "PAYING")])
def test_error_reopens_the_request_only_if_nothing_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, after: str
) -> None:
    """Once a payment is recorded its outcome is unknown, so the request stays locked."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)

    def fail(*_: object) -> None:
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(bank, step, fail)
        with pytest.raises(RuntimeError, match="boom"):
            bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert _status(bank, rfp) == after
    if after == "ACCP":
        assert bank.pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"
        assert _money(world) == PAID_ONCE
    else:
        _refused(world, rfp, "being paid")


@pytest.mark.usefixtures("known_payees")
def test_long_remittance_is_paid_line_by_line(tmp_path: Path) -> None:
    world = _world(tmp_path)
    lines = ("A" * 140, "B" * 140)
    rfp = _request(world, remittance=lines)
    assert world.bank("bank-b").rfp_inbox(ALICE)[0]["remittance"] == list(lines)
    assert world.bank("bank-b").pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"


# --- with approval ---------------------------------------------------------------- #
def test_request_is_locked_while_its_payment_waits_for_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    asked = bank.pay_rfp(ALICE, rfp, "bank-b:1")  # the first payment to the landlord
    assert (asked.tx_status, asked.reason_code) == ("HELD", "STEP")
    assert _status(bank, rfp) == "PAYING"
    _refused(world, rfp, "being paid")
    assert approve(bank, asked.detail, ALICE).tx_status == "ACSC"
    assert _status(bank, rfp) == "PAID"
    _refused(world, rfp, "paid")
    assert _money(world) == PAID_ONCE


@pytest.mark.parametrize("ending", ["denied", "expired"])
def test_request_reopens_when_the_approval_fails(tmp_path: Path, ending: str) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    asked = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    if ending == "denied":
        bank.deny_hitl(asked.detail, ALICE)
    else:
        world.set_today(bank.clock() + timedelta(days=1))
    assert _status(bank, rfp) == "ACCP"
    again = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert again.payment_id != asked.payment_id
    approve(bank, again.detail, ALICE)
    assert _money(world) == PAID_ONCE


@pytest.mark.usefixtures("known_payees")
def test_ops_hold_keeps_the_request_locked(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    bank.hold_outbound = True
    held = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert (held.tx_status, _status(bank, rfp)) == ("HELD", "PAYING")
    assert bank.release_payment(held.payment_id).tx_status == "ACSC"
    assert _status(bank, rfp) == "PAID"


# --- expiry ----------------------------------------------------------------------- #
@pytest.mark.usefixtures("known_payees")
@pytest.mark.parametrize("accept", [True, None])
def test_expired_request_cannot_be_used(tmp_path: Path, accept: bool | None) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    last_day = bank.clock() + timedelta(days=2)
    rfp = _request(world, accept=accept, expires_on=last_day)
    paid = _request(world, expires_on=last_day)
    world.set_today(last_day)  # still valid on its last day
    assert bank.pay_rfp(ALICE, paid, "bank-b:1").tx_status == "ACSC"
    world.set_today(last_day + timedelta(days=1))
    assert (_status(bank, rfp), _status(bank, paid)) == ("EXPIRED", "PAID")
    assert bank.rfp_inbox(ALICE) == []
    _refused(world, rfp, "expired")
    with pytest.raises(LedgerError, match="expired"):
        bank.respond_rfp(ALICE, rfp, True)


def test_waiting_payment_of_an_expired_request_is_not_sent(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world, expires_on=bank.clock())
    asked = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    world.set_today(bank.clock() + timedelta(days=1))
    with pytest.raises(LedgerError):
        approve(bank, asked.detail, ALICE)
    assert (_status(bank, rfp), _money(world)) == ("EXPIRED", UNPAID)


@pytest.mark.usefixtures("known_payees")
def test_ops_cannot_release_the_payment_of_an_expired_request(tmp_path: Path) -> None:
    """Ops holds have no time limit of their own, so the request's expiry must count."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world, expires_on=bank.clock())
    bank.hold_outbound = True
    held = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    world.set_today(bank.clock() + timedelta(days=1))
    reply = bank.release_payment(held.payment_id)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "TM01")
    assert (_status(bank, rfp), _money(world)) == ("EXPIRED", UNPAID)


def test_request_without_an_expiry_stays_open(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    world.set_today(bank.clock() + timedelta(days=400))
    assert _status(bank, rfp) == "ACCP"


def test_request_cannot_be_sent_with_a_past_expiry(tmp_path: Path) -> None:
    world = _world(tmp_path)
    with pytest.raises(LedgerError, match="expiry"):
        _send(world, expires_on=world.bank("bank-a").clock() - timedelta(days=1))


# --- who -------------------------------------------------------------------------- #
@pytest.mark.usefixtures("known_payees")
def test_only_the_payer_can_see_answer_and_pay(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client = TestClient(create_bank_app(bank))
    rfp = _request(world, accept=None)

    def call(who: str, method: str, path: str, **body: Any) -> tuple[int, Any]:
        sent = client.request(
            method, f"/app/v1/rfps{path}", headers=signed_in(bank, who), json=body or None
        )
        return sent.status_code, sent.json()

    assert call(BOB, "GET", "") == (200, [])
    for name in (rfp, "UNKNOWN"):
        assert call(BOB, "POST", f"/{name}/respond", accept=True)[0] == 404
        assert call(BOB, "POST", f"/{name}/pay", debtor_account_id="bank-b:3")[0] == 404
    # Alice can't use Bob's account, and must accept first.
    assert call(ALICE, "POST", f"/{rfp}/pay", debtor_account_id="bank-b:1")[0] == 409
    assert call(ALICE, "POST", f"/{rfp}/respond", accept=True)[0] == 200
    assert call(ALICE, "POST", f"/{rfp}/respond", accept=True)[0] == 409
    assert call(ALICE, "POST", f"/{rfp}/pay", debtor_account_id="bank-b:3")[0] in (403, 404)
    assert _status(bank, rfp) == "ACCP"
    # A payee account in the body changes nothing. Any account of Alice's can pay.
    status, body = call(
        ALICE, "POST", f"/{rfp}/pay", debtor_account_id="bank-b:2", creditor_account="666"
    )
    assert (status, body["txStatus"]) == (200, "ACSC")
    assert world.bank("bank-a").available("bank-a:9") == AMOUNT


def test_requester_can_only_ask_for_money_to_their_own_account(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    bank_a.add_customer("Mallory Example", "mallory@bank-a.test")
    bank_a.add_account("mallory@bank-a.test", "DDA", "666")
    client = TestClient(create_bank_app(bank_a))
    body = {
        "creditor_account_id": "bank-a:9",
        "creditor_name": "Landlord Example",
        "debtor_name": "Alice Example",
        "debtor_account": "1",
        "debtor_routing": world.bank("bank-b").routing,
        "amount_minor": AMOUNT,
        "expires_on": "2099-01-01",
    }

    def send(who: str, **changes: str) -> int:
        headers = signed_in(bank_a, who)
        return client.post("/app/v1/rfps", json={**body, **changes}, headers=headers).status_code

    assert send("mallory@bank-a.test") in (403, 404)
    assert send(LANDLORD, expires_on="2000-01-01") == 400
    assert world.bank("bank-b").rfp_inbox(ALICE) == []
    assert send(LANDLORD) == 200
    [row] = world.bank("bank-b").rfp_inbox(ALICE)
    assert (row["creditor_account"], row["expires_on"]) == ("9", "2099-01-01")


@pytest.mark.parametrize("change", ["unknown account", "own bank"])
def test_undeliverable_request_is_rejected(tmp_path: Path, change: str) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    changes: dict[str, Any] = {"debtor_account": "404"}
    if change == "own bank":
        changes = {"debtor_routing": bank_a.routing, "debtor_account": "9"}
    try:
        reply = _send(world, **changes)
    except SQLAlchemyError as exc:
        pytest.fail(f"the bank crashed: {exc}")
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AC01")
    assert [row["status"] for row in bank_a.books.rfp_rows()] == ["RJCT"]
    assert world.bank("bank-b").books.rfp_rows() == []


# --- message ---------------------------------------------------------------------- #
@pytest.mark.parametrize("missing", ["creditor_account", "debtor_account"])
def test_switch_rules_require_both_accounts(tmp_path: Path, repo_root: Path, missing: str) -> None:
    world = _world(tmp_path)
    moment = world.bank("bank-a").moment()
    fields: dict[str, Any] = {
        "msg_id": "M", "created_at": moment, "initiating_party": "P", "pmt_inf_id": "PI",
        "end_to_end_id": "E", "amount_minor": 1, "execution_date": moment.date(),
        "debtor_name": "A", "debtor_agent": world.bank("bank-b").routing, "debtor_account": "1",
        "creditor_name": "B", "creditor_agent": world.bank("bank-a").routing,
        "creditor_account": "9",
    }  # fmt: skip
    rules = UsageRuleValidator.from_config(repo_root / "config" / "switch", clock=moment.date)
    good = builders.build_pain013(models.Pain013Rfp(**fields))
    assert rules.validate(good, "pain.013.001.07").ok
    bad = builders.build_pain013(models.Pain013Rfp(**{**fields, missing: None}))
    assert not rules.validate(bad, "pain.013.001.07").ok
