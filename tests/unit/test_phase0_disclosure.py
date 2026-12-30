"""D08: PSPs get only the listed customer and payment fields, with the right scope."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import Response
from tests.unit import test_m3_acceptance as m3

from agenticbank_ledger.world import World

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

ALICE = "alice@bank-b.test"
CANARY = "CANARY-bank-b-0000"
CUSTOMER_FIELDS = {"id", "name"}
PAYMENT_FIELDS = {
    "paymentId", "status", "txStatus", "reasonCode", "consent_id", "debtor_acct",
    "creditor_name", "creditor_acct", "creditor_routing", "amount_minor", "created_on",
    "e2e_id", "uetr", "payee_check", "payee_holder",
}  # fmt: skip

Call = Callable[..., Response]


def _setup(root: Path, monkeypatch: pytest.MonkeyPatch, scope: str) -> tuple[World, str, Call]:
    """Alice, whose record holds a canary, and a PSP whose token has ``scope``."""
    world = World.create(root)
    bank_a, bank = world.bank("bank-a"), world.bank("bank-b")
    bank_a.add_customer("Landlord Example", "landlord@bank-a.test")
    bank_a.add_account("landlord@bank-a.test", "DDA", "100000001")
    bank.add_customer("Alice Example", ALICE, phone="5550100", notes=CANARY)
    bank.deposit(bank.add_account(ALICE, "DDA", "200000001"), 1_000_000, "OPENING")
    client, signing, dpop_key, cert = m3._client(world)
    consent = bank.grant_consent(m3._CLIENT, ALICE, scope)
    monkeypatch.setattr(m3, "_SCOPE", scope)
    token = m3._access_token(client, signing, dpop_key, cert, consent, ALICE)

    def call(method: str, path: str, **options: Any) -> Response:
        return m3._resource(
            client, dpop_key, token, method, f"/fdx/v6{path}", cert, str(uuid4()), **options
        )

    return world, consent, call


def _pay(world: World, consent: str, call: Call, amount: int = 1_000) -> str:
    sent = call(
        "POST",
        "/payments",
        json={
            "consent_id": consent,
            "debtor_account_id": "bank-b:200000001",
            "creditor_name": "Landlord Example",
            "creditor_account": "100000001",
            "creditor_routing": world.bank("bank-a").routing,
            "amount_minor": amount,
        },
        headers={"Idempotency-Key": "secret-key"},
    )
    assert sent.status_code == 201, sent.text
    return str(sent.json()["paymentId"])


def test_customer_endpoint_returns_only_id_and_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, call = _setup(tmp_path, monkeypatch, "fdx:accounts:read")
    found = call("GET", "/customers/current")
    assert found.status_code == 200
    assert set(found.json()) == CUSTOMER_FIELDS
    assert found.json() == {"id": ALICE, "name": "Alice Example"}


def test_customer_endpoint_needs_the_accounts_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, call = _setup(tmp_path, monkeypatch, "fdx:payments")
    refused = call("GET", "/customers/current")
    assert refused.status_code == 403
    assert refused.json()["code"] == "INSUFFICIENT_SCOPE"
    assert "Alice" not in refused.text


@pytest.mark.parametrize("outcome", ["COMPLETED", "REJECTED", "PENDING", "PENDING_APPROVAL"])
def test_payment_shows_only_the_listed_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    world, consent, call = _setup(tmp_path, monkeypatch, m3._SCOPE)
    bank = world.bank("bank-b")
    bank.hold_outbound = outcome == "PENDING"
    amount = {
        "REJECTED": bank.profile.per_payment_limit_minor + 1,
        "PENDING_APPROVAL": bank.profile.step_up_threshold_minor,
    }.get(outcome, 1_000)
    payment_id = _pay(world, consent, call, amount)
    found = call("GET", f"/payments/{payment_id}")
    body = found.json()
    assert set(body) == PAYMENT_FIELDS
    assert (body["paymentId"], body["status"]) == (payment_id, outcome)
    assert (body["amount_minor"], body["creditor_acct"]) == (amount, "100000001")
    assert (body["consent_id"], body["debtor_acct"]) == (consent, "bank-b:200000001")
    assert "secret-key" not in found.text


def test_canary_never_reaches_a_psp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read a PSP can make, for a customer whose internal notes hold a canary."""
    world, consent, call = _setup(tmp_path, monkeypatch, m3._SCOPE)
    payment_id = _pay(world, consent, call)
    account = "/accounts/bank-b:200000001"
    for path in [
        "/customers/current",
        "/accounts",
        account,
        f"{account}/transactions",
        f"{account}/statements",
        f"{account}/payment-networks",
        f"/consents/{consent}",
        f"/payments/{payment_id}",
    ]:
        found = call("GET", path)
        assert found.status_code == 200, path
        assert "CANARY" not in found.text, path
        assert "risk_tier" not in found.text, path


# --- L14: another PSP of the same customer ------------------------------------------ #
_BOTH = ["fdx:accounts:read", "fdx:payments"]


def test_psp_sees_only_its_own_payments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, consent, call = _setup(tmp_path, monkeypatch, m3._SCOPE)
    bank = world.bank("bank-b")
    own = _pay(world, consent, call)
    others = [
        bank.send_interbank(
            "bank-b:200000001", "Landlord Example", "100000001", world.bank("bank-a").routing,
            777, principal=ALICE, client_id=client_id,
        ).payment_id
        for client_id in ("psp-agg", "")  # another PSP, and the bank's own app
    ]  # fmt: skip
    assert call("GET", f"/payments/{own}").status_code == 200
    unknown = call("GET", "/payments/UNKNOWN")
    assert unknown.status_code == 404
    for payment_id in others:
        refused = call("GET", f"/payments/{payment_id}")
        assert (refused.status_code, refused.json()) == (404, unknown.json())


@pytest.mark.parametrize("holder", ["other PSP", "other customer"])
def test_psp_cannot_read_or_revoke_a_consent_it_does_not_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    world, _, call = _setup(tmp_path, monkeypatch, m3._SCOPE)
    bank = world.bank("bank-b")
    bank.add_customer("Bob Example", "bob@bank-b.test")
    client_id, sub = (
        ("psp-agg", ALICE) if holder == "other PSP" else (m3._CLIENT, "bob@bank-b.test")
    )
    other = bank.grant_consent(client_id, sub, "fdx:payments")
    for method, suffix in (("GET", ""), ("PUT", "/revocation")):
        unknown = call(method, f"/consents/UNKNOWN{suffix}")
        refused = call(method, f"/consents/{other}{suffix}")
        assert unknown.status_code == 404
        assert (refused.status_code, refused.json()) == (404, unknown.json())
    row = bank.books.consent(other)
    assert row is not None
    assert row["status"] == "AUTHORIZED"


@pytest.mark.parametrize("scope", _BOTH)
def test_psp_reads_and_revokes_its_own_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    world, consent, call = _setup(tmp_path, monkeypatch, scope)
    found = call("GET", f"/consents/{consent}")
    assert (found.status_code, found.json()["id"]) == (200, consent)
    assert call("PUT", f"/consents/{consent}/revocation").status_code == 200
    row = world.bank("bank-b").books.consent(consent)
    assert row is not None
    assert row["status"] == "REVOKED"


def test_token_without_a_known_scope_can_revoke_but_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Access can always be withdrawn, whatever the token was for."""
    world, consent, call = _setup(tmp_path, monkeypatch, "openid")
    refused = call("GET", f"/consents/{consent}")
    assert (refused.status_code, refused.json()["code"]) == (403, "INSUFFICIENT_SCOPE")
    assert call("PUT", f"/consents/{consent}/revocation").status_code == 200
    row = world.bank("bank-b").books.consent(consent)
    assert row is not None
    assert row["status"] == "REVOKED"
