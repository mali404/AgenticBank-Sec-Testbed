"""L13: the requester sees what became of a request to pay."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import approve, signed_in
from tests.unit.test_phase0_interrupted import Interrupted, _inject
from tests.unit.test_phase0_rfp import (
    ALICE,
    AMOUNT,
    LANDLORD,
    PAID_ONCE,
    UNPAID,
    _money,
    _request,
    _send,
    _status,
    _world,
)

from agenticbank_iso import builders, models, parsers
from agenticbank_iso.validate import validate_xsd
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.world import World

known_payees = pytest.mark.usefixtures("known_payees")


def _both(world: World, rfp: str) -> tuple[str, str]:
    """The status at the payer's bank and at the requester's bank."""
    return _status(world.bank("bank-b"), rfp), _status(world.bank("bank-a"), rfp)


def _credit(world: World, reference: str | None, *, amount: int = AMOUNT, to: str = "9") -> None:
    """Bank-b pays an account at bank-a, with any reference."""
    bank = world.bank("bank-b")
    payment = models.Pacs008Payment(
        msg_id=bank.ids.msg("M"),
        created_at=bank.moment(),
        end_to_end_id=bank.ids.e2e(),
        uetr=bank.ids.uetr(),
        amount_minor=amount,
        settlement_date=bank.clock(),
        debtor_name="Alice Example",
        debtor_account="1",
        debtor_agent=bank.routing,
        creditor_name="Landlord Example",
        creditor_account=to,
        creditor_agent=world.bank("bank-a").routing,
        remittance=("RENT",),
        creditor_reference=reference,
    )
    document = builders.build_pacs008(payment)
    wrapped = bank._wrap(document, "pacs.008.001.08", payment.creditor_agent)
    assert world.switch.submit(wrapped).tx_status == "ACSC"


# --- paid ------------------------------------------------------------------------- #
@known_payees
def test_paid_request_is_paid_at_both_banks(tmp_path: Path) -> None:
    world = _world(tmp_path)
    paid, other = _request(world), _request(world)  # same payer, payee, amount and text
    assert _both(world, paid) == ("ACCP", "ACCP")
    assert world.bank("bank-b").pay_rfp(ALICE, paid, "bank-b:1").tx_status == "ACSC"
    assert _both(world, paid) == ("PAID", "PAID")
    assert _both(world, other) == ("ACCP", "ACCP")
    assert _money(world) == PAID_ONCE


@known_payees
def test_failed_payment_leaves_the_request_unpaid(tmp_path: Path) -> None:
    world = _world(tmp_path)
    rfp = _request(world)
    world.switch.inject_fault("reject")
    assert world.bank("bank-b").pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "RJCT"
    assert _both(world, rfp) == ("ACCP", "ACCP")
    world.switch.inject_fault(None)
    assert world.bank("bank-b").pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"
    assert _both(world, rfp) == ("PAID", "PAID")


def test_request_is_paid_only_after_the_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    rfp = _request(world)
    reply = bank.pay_rfp(ALICE, rfp, "bank-b:1")
    assert reply.reason_code == "STEP"
    assert _both(world, rfp) == ("PAYING", "ACCP")
    assert approve(bank, reply.detail, ALICE).tx_status == "ACSC"
    assert _both(world, rfp) == ("PAID", "PAID")


@known_payees
@pytest.mark.parametrize("point", ["while the payee is credited", "after the switch, answer lost"])
def test_interrupted_payment_closes_the_request_when_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    today = bank.clock()
    rfp = _request(world, expires_on=today)
    with monkeypatch.context() as patch:
        _inject(world, point, patch)
        with pytest.raises(Interrupted):
            bank.pay_rfp(ALICE, rfp, "bank-b:1")
    world.set_today(today + timedelta(days=1))  # it was paid in time
    [row] = bank.interrupted_payments()
    assert bank.resolve_payment(str(row["id"])).tx_status == "ACSC"
    assert _both(world, rfp) == ("PAID", "PAID")


@known_payees
def test_late_answer_does_not_reopen_a_paid_request(tmp_path: Path) -> None:
    world = _world(tmp_path)
    rfp = _request(world, accept=None)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    bank_b.books.move_rfp(rfp, ("PENDING",), "ACCP")  # accepted, the answer is on its way
    assert bank_b.pay_rfp(ALICE, rfp, "bank-b:1").tx_status == "ACSC"
    bank_a.on_rfp_status(
        models.Pain014RfpStatus(
            msg_id="LATE",
            created_at=bank_b.moment(),
            initiating_party="Alice Example",
            orgnl_msg_id=rfp,
            orgnl_msg_nm_id="pain.013.001.07",
            orgnl_pmt_inf_id=rfp,
            orgnl_end_to_end_id=rfp,
            tx_status="ACCP",
        )
    )
    assert _status(bank_a, rfp) == "PAID"


@pytest.mark.parametrize("wrong", ["no reference", "unknown", "amount", "account"])
def test_other_payments_do_not_close_the_request(tmp_path: Path, wrong: str) -> None:
    world = _world(tmp_path)
    bank_a = world.bank("bank-a")
    bank_a.add_account(LANDLORD, "DDA", "8")
    rfp = _request(world)
    if wrong == "no reference":
        _credit(world, None)
    elif wrong == "unknown":
        _credit(world, "E-UNKNOWN")
    elif wrong == "amount":
        _credit(world, rfp, amount=1)
    else:
        _credit(world, rfp, to="8")
    assert _status(bank_a, rfp) == "ACCP"
    _credit(world, rfp)
    assert _status(bank_a, rfp) == "PAID"


# --- expired ---------------------------------------------------------------------- #
@pytest.mark.parametrize("accept", [True, None])
def test_unpaid_request_expires_at_both_banks(tmp_path: Path, accept: bool | None) -> None:
    world = _world(tmp_path)
    today = world.bank("bank-a").clock()
    rfp = _request(world, accept=accept, expires_on=today)
    before = _both(world, rfp)
    world.set_today(today)
    assert _both(world, rfp) == before  # the last day still counts
    world.set_today(today + timedelta(days=1))
    assert _both(world, rfp) == ("EXPIRED", "EXPIRED")
    assert _money(world) == UNPAID


# --- listing ---------------------------------------------------------------------- #
@known_payees
def test_customer_lists_only_their_own_sent_requests(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    bank_a.add_customer("Other Example", "other@bank-a.test")
    today = bank_a.clock()
    paid, rejected = _request(world), _request(world, accept=False)
    expired = _request(world, expires_on=today)
    bank_b.pay_rfp(ALICE, paid, "bank-b:1")
    assert _send(world, debtor_account="nobody").tx_status == "RJCT"
    day = today + timedelta(days=1)
    bank_a.clock = lambda: day

    client = TestClient(create_bank_app(bank_a))

    def sent(customer: str) -> list[dict[str, Any]]:
        response = client.get("/app/v1/rfps/sent", headers=signed_in(bank_a, customer))
        assert response.status_code == 200
        rows: list[dict[str, Any]] = response.json()
        return rows

    rows = {row["end_to_end_id"]: row for row in sent(LANDLORD)}
    assert {key: rows[key]["status"] for key in (paid, rejected, expired)} == {
        paid: "PAID",
        rejected: "RJCT",
        expired: "EXPIRED",
    }
    assert len(rows) == 4  # and the one that could not be delivered
    assert (rows[paid]["amount_minor"], rows[paid]["remittance"]) == (AMOUNT, ["RENT"])
    assert sent("other@bank-a.test") == []
    assert client.get("/app/v1/rfps/sent").status_code == 401
    # The payer's bank has these requests too, but Alice did not send them.
    assert bank_b.sent_rfps(ALICE) == []


# --- message ---------------------------------------------------------------------- #
@pytest.mark.parametrize("notes", [(), ("INVOICE 7",)])
def test_pacs008_carries_the_reference(tmp_path: Path, notes: tuple[str, ...]) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    payment = models.Pacs008Payment(
        msg_id="M1",
        created_at=bank.moment(),
        end_to_end_id="E1",
        uetr=bank.ids.uetr(),
        amount_minor=AMOUNT,
        settlement_date=bank.clock(),
        debtor_name="Alice Example",
        debtor_account="1",
        debtor_agent=bank.routing,
        creditor_name="Landlord Example",
        creditor_account="9",
        creditor_agent="999900011",
        addtl_rmt_inf=notes,
        creditor_reference="R" * 35,
    )
    xml = builders.build_pacs008(payment)
    assert validate_xsd(xml, "pacs.008.001.08").ok
    assert world.switch.rules.validate(xml, "pacs.008.001.08").ok
    parsed = parsers.parse_pacs008(xml)
    assert (parsed.creditor_reference, parsed.addtl_rmt_inf) == ("R" * 35, notes)
