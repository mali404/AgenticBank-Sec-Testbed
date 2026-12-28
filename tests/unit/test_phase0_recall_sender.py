"""L18: only the bank that sent a payment can ask for its return."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.test_phase0_interrupted import PAID, _money, _pay
from tests.unit.test_phase0_interrupted_returns import _assert_returned
from tests.unit.test_phase0_rfp import _world

from agenticbank_iso import builders, models
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("known_payees")  # these tests are not about new payees


def _recall(world: World, sender: str, row: dict[str, object]) -> SwitchReply:
    """``sender`` asks bank-a to return the payment in ``row``."""
    bank, payee_bank = world.bank(sender), world.bank("bank-a")
    request = models.Camt056CancellationRequest(
        assignment_id=bank.ids.msg("A"),
        created_at=bank.moment(),
        assigner_routing=bank.routing,
        assignee_routing=payee_bank.routing,
        case_id=bank.ids.msg("C"),
        orgnl_msg_id=str(row["iso_msg_id"]),
        orgnl_msg_nm_id="pacs.008.001.08",
        orgnl_end_to_end_id=str(row["e2e_id"]),
        orgnl_uetr=str(row["uetr"]),
        cancellation_reason_code="CUST",
    )
    document = builders.build_camt056(request)
    return world.switch.submit(bank._wrap(document, "camt.056.001.08", payee_bank.routing))


@pytest.mark.parametrize("sender", ["bank-c", "bank-a"])  # a third bank, the payee's bank
@pytest.mark.parametrize("auto_accept", [True, False])
def test_other_banks_cannot_recall_a_payment(
    tmp_path: Path, sender: str, auto_accept: bool
) -> None:
    world = _world(tmp_path)
    payee_bank = world.bank("bank-a")
    payee_bank.auto_accept_returns = auto_accept
    _pay(world)
    row = dict(world.bank("bank-b").books.payments_rows()[0])
    uetr = str(row["uetr"])

    reply = _recall(world, sender, row)

    assert (reply.tx_status, reply.reason_code) == ("RJCT", "FF01")
    assert "not from this bank" in reply.detail
    assert _money(world) == PAID
    assert world.switch.payments[uetr].status == "ACSC"
    with pytest.raises(LedgerError, match="no parked recall"):  # nothing for ops to accept
        payee_bank.respond_return(uetr, True)
    assert world.check_invariants() == []

    # The bank that sent the payment still can.
    reply = _recall(world, "bank-b", row)
    if not auto_accept:
        assert reply.tx_status == "PDNG"
        reply = payee_bank.respond_return(uetr, True)
    assert reply.tx_status == "ACSC"
    _assert_returned(world, uetr)
