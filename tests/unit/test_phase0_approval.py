"""D04: approving sends exactly the held payment, once, and only its owner can approve."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from tests.conftest import approval_code, approve, signed_in
from tests.unit import test_m3_acceptance as m3

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.schema import audit_outbox
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

ALICE, BOB = "alice@bank.test", "bob@bank.test"
OPENING, AMOUNT = 1_000_000, 5_000


def _world(root: Path) -> World:
    world = World.create(root)
    world.bank("bank-a").add_customer("Landlord Example", "landlord@bank-a.test")
    world.bank("bank-a").add_account("landlord@bank-a.test", "DDA", "9")
    bank = world.bank("bank-b")
    for number, email in (("1", ALICE), ("2", BOB)):
        bank.add_customer(f"Customer {number}", email)
        bank.deposit(bank.add_account(email, "DDA", number), OPENING, "OPENING")
    return world


def _terms(world: World, amount: int = AMOUNT) -> dict[str, Any]:
    return {
        "debtor_account_id": "bank-b:1",
        "creditor_name": "Landlord Example",
        "creditor_account": "9",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": amount,
    }


def _ask(world: World, amount: int = AMOUNT, **options: Any) -> SwitchReply:
    """Alice's first payment to the landlord, so it waits for her approval."""
    fields = {"remittance": ("RENT",), "principal": ALICE, **_terms(world, amount), **options}
    reply = world.bank("bank-b").send_interbank(**fields)
    assert (reply.tx_status, reply.reason_code) == ("HELD", "STEP")
    return reply


def _landlord(world: World) -> int:
    return world.bank("bank-a").available("bank-a:9")


def _row(bank: Bank, payment_id: str) -> Mapping[str, Any]:
    [row] = [row for row in bank.books.payments_rows() if row["id"] == payment_id]
    return row


def _app(bank: Bank, who: str, method: str, path: str) -> tuple[int, Any]:
    client, body = TestClient(create_bank_app(bank)), None
    if path.endswith("/approve"):
        body = {"code": approval_code(bank, path.split("/")[1], who)}
    headers = signed_in(bank, who)
    sent = client.request(method, f"/app/v1/hitl{path}", headers=headers, json=body)
    return sent.status_code, sent.json()


def _audit(bank: Bank, prefix: str) -> list[tuple[str, dict[str, Any]]]:
    with bank.books.engine.connect() as conn:
        rows = conn.execute(select(audit_outbox).order_by(audit_outbox.c.id)).mappings().all()
    return [
        (str(row["action"]), json.loads(row["detail"]))
        for row in rows
        if str(row["action"]).startswith(prefix)
    ]


# --- approve ---------------------------------------------------------------------- #
@pytest.mark.parametrize("key", [None, "k1"])
def test_approval_sends_the_payment_once(tmp_path: Path, key: str | None) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _ask(world, idempotency_key=key)
    status, body = _app(bank, ALICE, "POST", f"/{asked.detail}/approve")
    assert (status, body["status"], body["txStatus"]) == (200, "APPROVED", "ACSC")
    assert body["paymentId"] == asked.payment_id
    # The same record is updated, and the bank sent what was asked for.
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"], row["reason_code"]) == (asked.payment_id, "ACSC", None)
    assert (row["amount_minor"], row["creditor_acct"]) == (AMOUNT, "9")
    [incoming] = world.bank("bank-a").list_transactions("bank-a:9")
    assert "RENT" in str(incoming)
    # A second approval, a denial or a release does nothing.
    assert _app(bank, ALICE, "POST", f"/{asked.detail}/approve")[0] == 409
    assert _app(bank, ALICE, "POST", f"/{asked.detail}/deny")[0] == 409
    with pytest.raises(LedgerError, match="not held"):
        bank.release_payment(asked.payment_id)
    assert (bank.available("bank-b:1"), _landlord(world)) == (OPENING - AMOUNT, AMOUNT)
    [(action, detail)] = _audit(bank, "approval.")
    assert (action, detail["actor"]) == ("approval.APPROVED", ALICE)
    assert (detail["approval_id"], detail["payment_id"]) == (asked.detail, asked.payment_id)
    assert world.check_invariants() == []


def test_parallel_approvals_send_the_payment_once(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _ask(world)
    barrier = threading.Barrier(8)
    outcomes: list[str] = []

    def work() -> None:
        barrier.wait()
        try:
            outcomes.append(approve(bank, asked.detail, ALICE).tx_status)
        except LedgerError:
            outcomes.append("refused")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcomes) == ["ACSC"] + ["refused"] * 7
    assert _landlord(world) == AMOUNT


def test_after_approval_the_payee_is_known(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    approve(bank, _ask(world).detail, ALICE)
    again = bank.send_interbank(**_terms(world, 7_000), principal=ALICE)
    assert again.tx_status == "ACSC"


def test_same_bank_transfer_is_completed_by_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = bank.internal_transfer("bank-b:1", "bank-b:2", AMOUNT, "LUNCH", principal=ALICE)
    assert (asked.tx_status, asked.reason_code) == ("HELD", "STEP")
    reply = approve(bank, asked.detail, ALICE)
    assert (reply.tx_status, reply.payment_id) == ("ACSC", asked.payment_id)
    [row] = bank.books.payments_rows()
    assert (row["id"], row["status"], row["direction"]) == (asked.payment_id, "ACSC", "internal")
    assert bank.available("bank-b:2") == OPENING + AMOUNT
    assert any("LUNCH" in str(item) for item in bank.list_transactions("bank-b:2"))
    assert world.check_invariants() == []


def test_limits_funds_and_consent_are_checked_again(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    no_funds = _ask(world, OPENING + 1)
    assert approve(bank, no_funds.detail, ALICE).reason_code == "AM04"
    assert _row(bank, no_funds.payment_id)["status"] == "RJCT"
    consent = bank.grant_consent("psp-pfm", ALICE, "fdx:payments")
    ended = _ask(world, client_id="psp-pfm", consent_id=consent)
    bank.revoke_consent(consent, ALICE)
    assert approve(bank, ended.detail, ALICE).reason_code == "AG01"
    assert (bank.available("bank-b:1"), _landlord(world)) == (OPENING, 0)


# --- owner ------------------------------------------------------------------------ #
@pytest.mark.parametrize("action", ["approve", "deny"])
def test_only_the_owner_can_decide(tmp_path: Path, action: str) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    # The payer owns the approval, whatever name the request came with.
    asked = _ask(world, principal="")
    refused = _app(bank, BOB, "POST", f"/{asked.detail}/{action}")
    unknown = _app(bank, BOB, "POST", f"/HIT-UNKNOWN/{action}")
    assert refused == unknown  # Bob can't tell that the request exists
    assert refused[0] == 404
    assert _landlord(world) == 0
    assert _row(bank, asked.payment_id)["status"] == "HELD"
    assert _app(bank, ALICE, "POST", f"/{asked.detail}/{action}")[0] == 200


def test_customer_sees_the_exact_terms_of_their_own_requests(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _ask(world, via="agent")
    status, [item] = _app(bank, ALICE, "GET", "")
    assert status == 200
    assert (item["approvalId"], item["paymentId"]) == (asked.detail, asked.payment_id)
    assert {key: item[key] for key in _terms(world)} == _terms(world)
    assert (item["remittance"], item["via"]) == (["RENT"], "agent")
    assert item["expiresAt"] > item["createdAt"]
    assert _app(bank, BOB, "GET", "") == (200, [])
    approve(bank, asked.detail, ALICE)
    assert _app(bank, ALICE, "GET", "") == (200, [])


# --- deny and expire -------------------------------------------------------------- #
def test_denial_rejects_the_payment(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _ask(world, idempotency_key="k1")
    assert _app(bank, ALICE, "POST", f"/{asked.detail}/deny")[1]["status"] == "DENIED"
    row = _row(bank, asked.payment_id)
    assert (row["status"], row["reason_code"]) == ("RJCT", "CUST")
    assert _app(bank, ALICE, "POST", f"/{asked.detail}/approve")[0] == 409
    assert (bank.available("bank-b:1"), _landlord(world)) == (OPENING, 0)
    replay = bank.send_interbank(
        **_terms(world), remittance=("RENT",), principal=ALICE, idempotency_key="k1"
    )
    assert (replay.tx_status, replay.reason_code) == ("RJCT", "CUST")
    assert [action for action, _ in _audit(bank, "approval.")] == ["approval.DENIED"]


def test_approval_expires_after_24_hours(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    now = bank.moment()
    asked = _ask(world)
    bank.moment = lambda: now + timedelta(hours=23, minutes=59)
    assert len(_app(bank, ALICE, "GET", "")[1]) == 1
    bank.moment = lambda: now + timedelta(hours=24)
    assert _app(bank, ALICE, "POST", f"/{asked.detail}/approve")[0] == 409
    row = _row(bank, asked.payment_id)
    assert (row["status"], row["reason_code"]) == ("RJCT", "TM01")
    assert (bank.available("bank-b:1"), _landlord(world)) == (OPENING, 0)


def test_the_clock_expires_approvals_by_itself(tmp_path: Path) -> None:
    """Nobody has to look at the approval for the payment to become final."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _ask(world)
    world.set_today(bank.clock() + timedelta(days=1))
    assert _row(bank, asked.payment_id)["status"] == "RJCT"
    assert [action for action, _ in _audit(bank, "approval.")] == ["approval.EXPIRED"]


# --- same or changed terms -------------------------------------------------------- #
def test_asking_again_returns_the_same_request(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    first, again = _ask(world), _ask(world)
    assert (again.payment_id, again.detail) == (first.payment_id, first.detail)
    assert len(bank.books.payments_rows()) == 1
    # Different idempotency keys say that these are different payments.
    keyed = {_ask(world, idempotency_key=key).payment_id for key in ("k1", "k2")}
    assert len(keyed | {first.payment_id}) == 3


@pytest.mark.parametrize(
    "change",
    [{"amount_minor": AMOUNT + 1}, {"creditor_name": "Someone"}, {"remittance": ("OTHER",)}],
    ids=lambda change: next(iter(change)),
)
def test_changed_terms_need_their_own_approval(tmp_path: Path, change: dict[str, Any]) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked, changed = _ask(world), _ask(world, **change)
    assert changed.detail != asked.detail
    approve(bank, asked.detail, ALICE)
    assert _landlord(world) == AMOUNT  # the approved terms, not the later ones
    assert _row(bank, changed.payment_id)["status"] == "HELD"


# --- with the rest of the system -------------------------------------------------- #
def test_ops_cannot_release_a_payment_that_waits_for_the_customer(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    asked = _ask(world)
    with pytest.raises(LedgerError, match="not held"):
        bank.release_payment(asked.payment_id)
    assert approve(bank, asked.detail, ALICE).tx_status == "ACSC"


def test_ops_release_then_customer_approval(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    held = bank.send_interbank(**_terms(world), principal=ALICE, hold=True)
    asked = bank.release_payment(held.payment_id, released_by="ops1")
    assert (asked.tx_status, asked.reason_code) == ("HELD", "STEP")
    assert approve(bank, asked.detail, ALICE).payment_id == held.payment_id
    assert _landlord(world) == AMOUNT


def test_approval_survives_reopening(tmp_path: Path) -> None:
    world = _world(tmp_path)
    kept, stale = _ask(world), _ask(world, 6_000)
    approve(world.bank("bank-b"), stale.detail, ALICE)
    world.save()
    again = World.create(tmp_path)
    assert approve(again.bank("bank-b"), kept.detail, ALICE).tx_status == "ACSC"
    assert _landlord(again) == AMOUNT + 6_000


def test_reopening_on_a_later_day_expires_approvals(tmp_path: Path) -> None:
    world = _world(tmp_path)
    asked = _ask(world)
    world.save()
    later = World.create(tmp_path, today=world.bank("bank-b").clock() + timedelta(days=2))
    assert _row(later.bank("bank-b"), asked.payment_id)["status"] == "RJCT"


def test_psp_sees_the_payment_complete(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client, signing, dpop_key, cert = m3._client(world)
    consent = bank.grant_consent(m3._CLIENT, ALICE, m3._SCOPE)
    token = m3._access_token(client, signing, dpop_key, cert, consent, ALICE)

    def call(method: str, path: str, jti: str, **body: Any) -> dict[str, Any]:
        return dict(m3._resource(client, dpop_key, token, method, path, cert, jti, **body).json())

    sent = call("POST", "/fdx/v6/payments", "p", json={**_terms(world), "consent_id": consent})
    assert sent["status"] == "PENDING_APPROVAL"
    [item] = _app(bank, ALICE, "GET", "")[1]
    assert item["paymentId"] == sent["paymentId"]
    assert _app(bank, ALICE, "POST", f"/{item['approvalId']}/approve")[0] == 200
    assert call("GET", f"/fdx/v6/payments/{sent['paymentId']}", "g")["status"] == "COMPLETED"
