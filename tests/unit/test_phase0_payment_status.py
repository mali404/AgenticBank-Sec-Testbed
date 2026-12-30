"""D11: PSPs see one truthful status, and it follows the payment."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.test_phase0_payment_identity import (
    KNOWN,
    OVER_LIMIT,
    UNKNOWN,
    _setup,
)

from agenticbank_fdx.api import payment_status

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")


def _shown(body: dict[str, object]) -> tuple[object, object, object]:
    return body["status"], body["txStatus"], body["reasonCode"]


def test_settled_and_rejected_payments(tmp_path: Path) -> None:
    _, pay, fetch = _setup(tmp_path)
    for jti, amount, creditor, expected in [
        ("a", 1_000, KNOWN, ("COMPLETED", "ACSC", None)),
        ("b", OVER_LIMIT, KNOWN, ("REJECTED", "RJCT", "AM02")),
        ("c", 1_000, UNKNOWN, ("REJECTED", "RJCT", "AC01")),
    ]:
        payment_id, body = pay(jti, amount, creditor)  # HTTP 201 in every case
        assert _shown(body) == expected
        assert _shown(fetch(payment_id)) == expected


@pytest.mark.parametrize(
    ("amount", "final"),
    [(1_000, ("COMPLETED", "ACSC", None)), (OVER_LIMIT, ("REJECTED", "RJCT", "AM02"))],
)
def test_ops_hold_is_pending_until_it_is_released(
    tmp_path: Path, amount: int, final: tuple[object, ...]
) -> None:
    world, pay, fetch = _setup(tmp_path)
    bank = world.bank("bank-c")
    bank.hold_outbound = True
    payment_id, body = pay("a", amount, key="k1")
    assert _shown(body) == _shown(fetch(payment_id)) == ("PENDING", "HELD", None)
    bank.release_payment(payment_id)
    assert _shown(fetch(payment_id)) == final
    replayed_id, replay = pay("b", amount, key="k1")
    assert replayed_id == payment_id
    assert _shown(replay) == final


def test_step_up_is_pending_approval(tmp_path: Path) -> None:
    world, pay, fetch = _setup(tmp_path)
    amount = world.bank("bank-c").profile.step_up_threshold_minor
    expected = ("PENDING_APPROVAL", "HELD", "STEP")
    payment_id, body = pay("a", amount, key="k1")
    assert _shown(body) == _shown(fetch(payment_id)) == expected
    replayed_id, replay = pay("b", amount, key="k1")
    assert replayed_id == payment_id
    assert _shown(replay) == expected


def test_recalled_payment_is_returned(tmp_path: Path) -> None:
    world, pay, fetch = _setup(tmp_path)
    payment_id, _ = pay("a", 1_000)
    uetr = str(fetch(payment_id)["uetr"])
    assert world.bank("bank-c").request_return(uetr).tx_status == "ACSC"
    assert _shown(fetch(payment_id)) == ("RETURNED", "RETURNED", None)


@pytest.mark.parametrize("status", ["PENDING", "RELEASED"])
def test_payment_in_progress_is_pending(status: str) -> None:
    assert payment_status(status, None) == "PENDING"


@pytest.mark.parametrize("status", ["", "PDNG", "SOMETHING"])
def test_unknown_status_is_an_error(status: str) -> None:
    with pytest.raises(ValueError, match="unknown payment status"):
        payment_status(status, None)
