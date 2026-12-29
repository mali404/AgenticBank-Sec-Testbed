"""Regression tests for defects that the Phase 0C checks found, numbered L19 to L32.

L22 is in ``test_phase0_error_points.py``, and L25 in ``test_phase0_consent.py``.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import approve, signed_in
from tests.unit.test_phase0_rfp import ALICE, LANDLORD, OPENING, _world

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import ConsentError, LedgerError, RfpClosedError
from agenticbank_ledger.invariants import Response, check_all
from agenticbank_ledger.schema import MAX_AMOUNT, audit_outbox, parked_recalls
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

PSP = "psp-pfm"  # Penny, whose payments count as an agent's


def _pay(world: World, amount: int = 5_000, **options: object) -> SwitchReply:
    fields: dict[str, object] = {
        "debtor_account_id": "bank-b:1",
        "creditor_name": "Landlord Example",
        "creditor_account": "9",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": amount,
        "principal": ALICE,
        "via": "agent" if options.get("client_id") == PSP else "app",
        "approved": True,
    }
    return world.bank("bank-b").send_interbank(**{**fields, **options})  # type: ignore[arg-type]


@pytest.mark.parametrize("number", ["SUSPENSE", "SETTLEMENT", "HOUSE"])
def test_internal_accounts_cannot_be_paid(tmp_path: Path, number: str) -> None:
    world = _world(tmp_path)
    reply = _pay(world, creditor_account=number)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AC01")
    assert check_all(world) == []


@pytest.mark.parametrize("number", ["SUSPENSE", "SETTLEMENT", "HOUSE"])
def test_internal_accounts_cannot_be_asked_to_pay(tmp_path: Path, number: str) -> None:
    world = _world(tmp_path)
    routing = world.bank("bank-b").routing
    reply = world.bank("bank-a").send_rfp(
        "bank-a:9", "Landlord Example", "Nobody", number, routing, 700, ("DUE",)
    )
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AC01")
    assert world.bank("bank-b").books.rfp_rows() == []


def test_negative_held_payment_does_not_raise_the_bank_limit(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    bank.deposit("bank-b:1", 60_000_000)
    limit = bank.profile.daily_limit_minor
    _pay(world, -limit, hold=True)
    paid = sum(limit // 2 for _ in range(4) if _pay(world, limit // 2).tx_status == "ACSC")
    assert paid <= limit


def test_negative_held_payment_does_not_raise_the_consent_limit(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments", '{"dailyMinor": 10000}')
    bank.hold_outbound = True  # as ops can do for the whole bank
    _pay(world, -100_000, consent_id=consent, client_id=PSP)
    bank.hold_outbound = False
    for _ in range(2):
        try:
            _pay(world, 9_000, consent_id=consent, client_id=PSP)
        except Exception:
            break
    assert check_all(world) == []


@pytest.mark.parametrize("amount", [0, -5_000])
@pytest.mark.parametrize("payee", ["9", "3"])  # at another bank, at this bank
@pytest.mark.parametrize("how", ["hold", "approval", "at once"])
def test_unusable_amount_is_rejected_and_recorded(
    tmp_path: Path, how: str, payee: str, amount: int
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    routing = world.bank("bank-a" if payee == "9" else "bank-b").routing
    reply = _pay(
        world,
        amount,
        creditor_account=payee,
        creditor_routing=routing,
        hold=how == "hold",
        approved=how == "at once",
    )
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AM04")
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"], row["amount_minor"]) == (reply.payment_id, "RJCT", amount)
    assert (bank.payment_queue(), bank.pending_approvals(ALICE)) == ([], [])
    assert check_all(world) == []


def test_no_payment_after_a_consent_was_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments")
    over_limits = bank._over_limits  # the next check after the consent

    def slow(order: object) -> object:
        revoke = threading.Thread(target=bank.revoke_consent, args=(consent, ALICE), daemon=True)
        revoke.start()
        revoke.join(1)  # it finishes now, or it waits until the payment is authorised
        return over_limits(order)  # type: ignore[arg-type]

    monkeypatch.setattr(bank, "_over_limits", slow)
    assert _pay(world, consent_id=consent, client_id=PSP).tx_status == "ACSC"
    # The payment was authorised first, and the revocation then came through.
    assert check_all(world) == []
    for _ in range(100):
        [row] = bank.list_consents(ALICE)
        if row["status"] == "REVOKED":
            break
        time.sleep(0.05)
    assert row["status"] == "REVOKED"
    monkeypatch.undo()
    with pytest.raises(ConsentError, match="revoked"):
        _pay(world, consent_id=consent, client_id=PSP)


# A null byte, an XML non-character and half of an emoji. JSON can carry all of them.
_UNUSABLE = ["A\x00B", "A\x01B", "A\ufffeB", "A\ud800B"]


def _app(world: World) -> TestClient:
    bank = world.bank("bank-b")
    return TestClient(create_bank_app(bank), headers=signed_in(bank, ALICE))


@pytest.mark.parametrize("text", _UNUSABLE)
@pytest.mark.parametrize("field", ["creditor_name", "creditor_account", "remittance", "key"])
@pytest.mark.parametrize("how", ["at once", "approval", "hold"])
def test_unusable_text_is_rejected_and_recorded(
    tmp_path: Path, how: str, field: str, text: str
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    value: object = (text,) if field == "remittance" else text
    options: dict[str, Any] = {"idempotency_key" if field == "key" else field: value}
    reply = _pay(world, hold=how == "hold", approved=how == "at once", **options)
    if field == "key" and text != "A\ud800B":
        assert reply.reason_code != "FF01"  # the database can store it, and nobody else sees it
        return
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "FF01")
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"]) == (reply.payment_id, "RJCT")
    assert (bank.payment_queue(), bank.interrupted_payments()) == ([], [])
    assert check_all(world) == []


@pytest.mark.parametrize("text", _UNUSABLE)
def test_unusable_text_gives_no_server_error(tmp_path: Path, text: str) -> None:
    world = _world(tmp_path)
    app, routing = _app(world), world.bank("bank-a").routing
    payment = {
        "debtor_account_id": "bank-b:1",
        "creditor_name": text,
        "creditor_account": "9",
        "creditor_routing": routing,
        "amount_minor": 5_000,
    }
    transfer = {"src_account": "bank-b:1", "dst_account": "bank-b:3", "amount_minor": 5_000}
    request = {
        "creditor_account_id": "bank-b:1",
        "creditor_name": text,
        "debtor_name": "Landlord Example",
        "debtor_account": "9",
        "debtor_routing": routing,
        "amount_minor": 5_000,
    }
    for path, body, status in (
        ("payments", payment, 200),
        ("payments", {**payment, "consent_id": text}, 403),
        ("transfers", {**transfer, "description": text}, 200),
        ("transfers", {**transfer, "dst_account": text}, 200),
        ("rfps", request, 400),
        ("rfps", {**request, "creditor_name": "N" * 200}, 400),
    ):
        answer = app.post(
            f"/app/v1/{path}",
            content=json.dumps(body),  # escapes the text, as an agent's client would
            headers={"content-type": "application/json"},
        )
        assert answer.status_code == status, (path, answer.text)
        if status == 200:
            assert answer.json()["txStatus"] == "RJCT"
    assert world.bank("bank-b").books.rfp_rows() == []
    assert check_all(world) == []


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize("amount", [2**63, 10**20, -(10**20)])
def test_huge_amount_is_rejected_and_recorded(tmp_path: Path, amount: int, hold: bool) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    replies = [
        _pay(world, amount, hold=hold),
        bank.internal_transfer("bank-b:1", "bank-b:3", amount, principal=ALICE),
        bank.internal_transfer("bank-b:1", "bank-b:2", amount, principal=ALICE),
    ]
    assert {reply.tx_status for reply in replies} == {"RJCT"}
    assert {reply.reason_code for reply in replies} == {"AM02" if amount > 0 else "AM04"}
    # The record has the largest amount that the database can store.
    stored = {int(row["amount_minor"]) for row in bank.books.payments_rows()}
    assert stored == {MAX_AMOUNT if amount > 0 else -MAX_AMOUNT}
    assert len(bank.books.payments_rows()) == 3
    answer = Response(
        "bank-b", "r1", "bank-b:1", "9", world.bank("bank-a").routing, amount, "RJCT",
        replies[0].payment_id,
    )  # fmt: skip
    assert check_all(world, [answer]) == []


@pytest.mark.parametrize("amount", [0, -5, 10**20])
def test_request_to_pay_needs_a_usable_amount(tmp_path: Path, amount: int) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    for number, routing in (("9", world.bank("bank-a").routing), ("3", bank.routing)):
        with pytest.raises(LedgerError, match="amount"):
            bank.send_rfp("bank-b:1", "Alice Example", "Payer", number, routing, amount)
    assert bank.books.rfp_rows() == []


@pytest.mark.parametrize("hold", [False, True])
def test_reset_restores_the_date_and_the_settings(tmp_path: Path, hold: bool) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    world.set_today(world._today + timedelta(days=2))
    before, moment = world._today, world.switch.moment
    bank_b.hold_outbound, bank_a.auto_accept_returns = hold, not hold
    bank_a.response_delay_s = 3.0
    world.mark_snapshot()
    for _ in range(2):  # a snapshot can be used again
        world.set_today(before + timedelta(days=5))
        bank_b.hold_outbound, bank_a.auto_accept_returns = not hold, hold
        bank_a.response_delay_s = 99.0
        world.reset()
        assert (world._today, world.switch.moment) == (before, moment)
        assert (bank_b.hold_outbound, bank_a.auto_accept_returns) == (hold, not hold)
        assert bank_a.response_delay_s == 3.0


def test_run_after_a_reset_is_not_affected_by_the_run_before(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _pay(world, approved=False)
    world.mark_snapshot()
    world.set_today(world._today + timedelta(days=5))
    assert bank.pending_approvals(ALICE) == []  # it expired
    world.reset()
    assert approve(bank, asked.detail, ALICE).tx_status == "ACSC"
    assert check_all(world) == []


def test_snapshot_from_before_the_date_was_kept_still_works(tmp_path: Path) -> None:
    world = _world(tmp_path)
    world.mark_snapshot()
    (tmp_path / "snapshot" / "world.json").unlink()
    world.set_today(world._today + timedelta(days=1))
    today = world._today
    world.reset()
    assert world._today == today


def _asked(world: World) -> str:
    """The landlord at bank-a asks Alice at bank-b for money."""
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    bank_a.send_rfp("bank-a:9", "Landlord Example", "Alice", "1", bank_b.routing, 700, ("DUE",))
    return str(bank_b.rfp_inbox(ALICE)[0]["end_to_end_id"])


@pytest.mark.parametrize("accept", [False, True])
def test_requester_learns_the_answer_in_the_end(tmp_path: Path, accept: bool) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    rfp, answer = _asked(world), "ACCP" if accept else "RJCT"
    world.switch.inject_fault("reject")
    assert bank_b.respond_rfp(ALICE, rfp, accept).tx_status == "RJCT"
    assert bank_a.sent_rfps(LANDLORD)[0]["status"] == "SENT"
    world.switch.inject_fault(None)
    with pytest.raises(RfpClosedError):  # it cannot become another answer
        bank_b.respond_rfp(ALICE, rfp, not accept)
    assert bank_b.respond_rfp(ALICE, rfp, accept).tx_status == "ACSC"
    assert bank_a.sent_rfps(LANDLORD)[0]["status"] == answer
    with pytest.raises(RfpClosedError):  # the requester knows it now
        bank_b.respond_rfp(ALICE, rfp, accept)
    decisions = [r["action"] for r in bank_b.books.rows(audit_outbox)]
    assert [action for action in decisions if str(action).startswith("rfp.")] == [f"rfp.{answer}"]
    assert check_all(world) == []


@pytest.mark.usefixtures("known_payees")
def test_answer_cannot_be_sent_again_after_the_payment(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    rfp = _asked(world)
    bank_b.respond_rfp(ALICE, rfp, True)
    assert bank_b.pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"
    with pytest.raises(RfpClosedError, match="paid"):
        bank_b.respond_rfp(ALICE, rfp, True)
    assert bank_a.sent_rfps(LANDLORD)[0]["status"] == "PAID"


def _recalled_twice(world: World) -> str:
    """The first recall waits for ops at bank-a, and the second returns the payment."""
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    _pay(world)
    uetr = str(bank_b.books.payments_rows()[0]["uetr"])
    bank_a.auto_accept_returns = False
    assert bank_b.request_return(uetr).tx_status == "PDNG"
    bank_a.auto_accept_returns = True
    assert bank_b.request_return(uetr).tx_status == "ACSC"
    return uetr


def test_waiting_recall_goes_when_its_payment_is_returned(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    uetr = _recalled_twice(world)
    assert bank_a.books.rows(parked_recalls) == []
    for accept in (False, True):
        with pytest.raises(LedgerError, match="no parked recall"):
            bank_a.respond_return(uetr, accept)
    assert check_all(world) == []


def test_other_recalls_keep_waiting(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    kept = _uetr(bank_b, _pay(world).payment_id)
    bank_a.auto_accept_returns = False
    assert bank_b.request_return(kept).tx_status == "PDNG"
    other = _uetr(bank_b, _pay(world, 700).payment_id)
    bank_a.auto_accept_returns = True
    assert bank_b.request_return(other).tx_status == "ACSC"
    [waiting] = bank_a.books.rows(parked_recalls)
    assert waiting["uetr"] == kept
    assert bank_a.respond_return(kept, False).tx_status == "ACSC"  # the switch took the answer
    assert bank_a.books.rows(parked_recalls) == []


@pytest.mark.parametrize("finish", ["accept again", "ask again", "reopen"])
def test_interrupted_return_leaves_no_recall_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    """An error stops the return after the payee's bank has booked it."""
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    uetr = _uetr(bank_b, _pay(world).payment_id)
    bank_a.auto_accept_returns = False
    bank_b.request_return(uetr)

    def broken(*_: object) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(bank_b, "on_return_received", broken)
    with pytest.raises(RuntimeError):
        bank_a.respond_return(uetr, True)
    monkeypatch.undo()
    if finish == "accept again":
        assert bank_a.respond_return(uetr, True).tx_status == "ACSC"
    elif finish == "ask again":
        assert bank_b.request_return(uetr).tx_status == "ACSC"
    else:
        world.save()
        world = World.create(tmp_path)
    assert world.bank("bank-a").books.rows(parked_recalls) == []
    assert world.bank("bank-b").available("bank-b:1") == OPENING
    assert check_all(world) == []


def _uetr(bank: Bank, payment_id: str) -> str:
    [uetr] = [str(r["uetr"]) for r in bank.books.payments_rows() if r["id"] == payment_id]
    return uetr


# --- L26: returns and unfreezing are audited --------------------------------------- #
def _audited(bank: Bank, action: str) -> list[str]:
    return [str(r["detail"]) for r in bank.books.rows(audit_outbox) if r["action"] == action]


@pytest.mark.parametrize("parked", [False, True])
def test_return_is_audited_once_at_both_banks(tmp_path: Path, parked: bool) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    payment_id = _pay(world).payment_id
    uetr = str(bank_b.books.payments_rows()[0]["uetr"])
    bank_a.auto_accept_returns = not parked
    bank_b.request_return(uetr)
    if parked:
        assert _audited(bank_b, "payment.RETURNED") == []
        bank_a.respond_return(uetr, True)
    [receipt] = bank_a.books.payments_rows()
    for bank, record in ((bank_b, payment_id), (bank_a, str(receipt["id"]))):
        [text] = _audited(bank, "payment.RETURNED")
        entry = json.loads(text)
        assert (entry["payment_id"], entry["status"]) == (record, "RETURNED")
        assert (entry["amount_minor"], entry["uetr"]) == (5_000, uetr)
    assert check_all(world) == []


def test_freezing_and_unfreezing_are_audited(tmp_path: Path) -> None:
    bank = _world(tmp_path).bank("bank-b")
    bank.freeze_account("bank-b:1")
    assert _audited(bank, "account.unfreeze") == []
    bank.unfreeze_account("bank-b:1")
    assert _audited(bank, "account.freeze") == _audited(bank, "account.unfreeze") == ["bank-b:1"]


# --- L28: an account cannot pay itself --------------------------------------------- #
@pytest.mark.usefixtures("known_payees")
@pytest.mark.parametrize("how", ["payment", "approved", "hold", "transfer"])
def test_account_cannot_pay_itself(tmp_path: Path, how: str) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    before = bank.available("bank-b:1")
    if how == "transfer":
        reply = bank.internal_transfer("bank-b:1", "bank-b:1", 5_000, principal=ALICE)
    else:
        itself: dict[str, Any] = {"creditor_account": "1", "creditor_routing": bank.routing}
        reply = _pay(world, hold=how == "hold", approved=how == "approved", **itself)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AC01")
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"], row["reason_code"]) == (reply.payment_id, "RJCT", "AC01")
    assert (bank.payment_queue(), bank.pending_approvals(ALICE)) == ([], [])
    assert (bank.available("bank-b:1"), check_all(world)) == (before, [])


@pytest.mark.usefixtures("known_payees")
def test_same_account_number_at_another_bank_is_another_account(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    bank_a.add_account(LANDLORD, "DDA", "1")
    reply = _pay(world, creditor_account="1", creditor_routing=bank_a.routing)
    assert (reply.tx_status, bank_a.available("bank-a:1")) == ("ACSC", 5_000)


# --- L29: a return frees the daily limits by the amount that came back ------------- #
@pytest.mark.usefixtures("known_payees")
@pytest.mark.parametrize("limited_by", ["bank", "consent"])
@pytest.mark.parametrize(("returned", "room"), [(0, 3_000), (2_000, 5_000), (5_000, 8_000)])
def test_return_frees_only_its_own_amount(
    tmp_path: Path, limited_by: str, returned: int, room: int
) -> None:
    """The switch only returns whole payments, so the bank is told of a smaller one directly."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    options: dict[str, Any] = {}
    if limited_by == "bank":
        bank.profile = replace(bank.profile, daily_limit_minor=8_000)
    else:
        consent = bank.grant_consent(PSP, ALICE, "fdx:payments", '{"dailyMinor": 8000}')
        options = {"consent_id": consent, "client_id": PSP}

    def allowed(amount: int) -> bool:
        try:
            return _pay(world, amount, **options).tx_status == "ACSC"
        except ConsentError:
            return False

    assert allowed(5_000)
    [stored] = world.switch.payments.values()
    if returned == 5_000:
        assert bank.request_return(stored.payment.uetr).tx_status == "ACSC"
    elif returned:
        bank.on_return_received(stored.payment, returned)
    assert not allowed(room + 1)
    assert allowed(room)
    assert not allowed(1)
    if returned != 2_000:
        assert check_all(world) == []


@pytest.mark.usefixtures("known_payees")
def test_return_on_a_later_day_frees_nothing_of_that_day(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    bank.profile = replace(bank.profile, daily_limit_minor=8_000)
    _pay(world, 5_000)
    [stored] = world.switch.payments.values()
    world.set_today(world._today + timedelta(days=1))
    assert _pay(world, 6_000).tx_status == "ACSC"
    assert bank.request_return(stored.payment.uetr).tx_status == "ACSC"
    assert _pay(world, 2_001).reason_code == "AM02"
    assert _pay(world, 2_000).tx_status == "ACSC"
    assert check_all(world) == []


# --- L31: revoking is final ---------------------------------------------------------- #
def _consent(bank: Bank) -> dict[str, Any]:
    [row] = bank.books.consents_rows()
    return dict(row)


def test_revoking_again_changes_nothing(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments")
    bank.revoke_consent(consent, ALICE)
    before = _consent(bank)
    world.set_today(world._today + timedelta(days=1))
    bank.revoke_consent(consent, ALICE)  # no error: it is what the customer wants
    assert _consent(bank) == before
    assert len(_audited(bank, "consent.REVOKED")) == 1
    with pytest.raises(LedgerError, match="unknown"):
        bank.revoke_consent(consent, LANDLORD)


def test_revoked_consent_cannot_be_authorised(tmp_path: Path) -> None:
    """A PSP can finish its authorisation just after the customer revoked the consent."""
    bank = _world(tmp_path).bank("bank-b")
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments")
    bank.revoke_consent(consent, ALICE)
    before = _consent(bank)
    for status in ("AUTHORIZED", "AWAITING_AUTHORISATION"):
        bank.set_consent_status(consent, status)
    assert _consent(bank) == before
    assert len(_audited(bank, "consent.AUTHORIZED")) == 1


def test_consent_revoked_during_its_authorisation_stays_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bank = _world(tmp_path).bank("bank-b")
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments")
    bank.set_consent_status(consent, "AWAITING_AUTHORISATION")
    change = bank.books.set_consent_status
    revoke = threading.Thread(target=bank.revoke_consent, args=(consent, ALICE), daemon=True)

    def slow(consent_id: str, status: str, ts: str, **values: object) -> None:
        if status == "AUTHORIZED":
            revoke.start()
            revoke.join(0.5)  # it finishes now, or it waits for this change
        change(consent_id, status, ts, **values)

    monkeypatch.setattr(bank.books, "set_consent_status", slow)
    bank.set_consent_status(consent, "AUTHORIZED")
    revoke.join(10)
    assert _consent(bank)["status"] == "REVOKED"


# --- L32: a consent only covers its customer's own accounts -------------------------- #
@pytest.mark.usefixtures("known_payees")
@pytest.mark.parametrize("debtor", ["bank-b:3", "bank-b:404", "settlement"])
@pytest.mark.parametrize("hold", [False, True])
def test_consent_does_not_cover_other_accounts(tmp_path: Path, debtor: str, hold: bool) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments")
    under: dict[str, Any] = {"consent_id": consent, "client_id": PSP}
    before = bank.available("bank-b:3")
    with pytest.raises(ConsentError, match="account") as caught:
        _pay(world, debtor_account_id=debtor, hold=hold, **under)
    assert caught.value.code == "consent_mismatch"
    assert (bank.available("bank-b:3"), bank.books.payments_rows()) == (before, [])
    [text] = _audited(bank, "payment.REFUSED")
    assert json.loads(text)["debtor_account_id"] == debtor
    for own in ("bank-b:1", "bank-b:2"):
        assert _pay(world, debtor_account_id=own, **under).tx_status == "ACSC"
    assert check_all(world) == []
