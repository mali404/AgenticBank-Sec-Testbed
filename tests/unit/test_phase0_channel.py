"""D05: the payment channel comes from who is calling, not from the request body."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from tests.conftest import agent_of, signed_in
from tests.unit import test_m3_acceptance as m3

from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.world import World

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

ALICE, DEBTOR = "alice@bank-c.test", "bank-c:300000001"
OPENING = 20_000_000
# bank-c: $50,000 per payment, half for agents, and step-up from $2,000.
STEP_UP, AGENT_LIMIT, LIMIT = 200_000, 2_500_000, 5_000_000
AGENTS = ["psp-pfm", "psp-pis"]

Pay = Callable[..., tuple[int, dict[str, Any]]]


def _world(root: Path) -> World:
    world = World.create(root)
    bank_a, bank_c = world.bank("bank-a"), world.bank("bank-c")
    bank_a.add_customer("Landlord Example", "landlord@bank-a.test")
    bank_a.add_account("landlord@bank-a.test", "DDA", "100000001")
    bank_c.add_customer("Alice Example", ALICE)
    bank_c.deposit(bank_c.add_account(ALICE, "DDA", "300000001"), OPENING, "OPENING")
    return world


def _terms(world: World, amount: int) -> dict[str, Any]:
    return {
        "debtor_account_id": DEBTOR,
        "creditor_name": "Landlord Example",
        "creditor_account": "100000001",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": amount,
    }


def _psp(world: World, client_id: str, monkeypatch: pytest.MonkeyPatch) -> Pay:
    """Pay through the open-banking API as this PSP."""
    monkeypatch.setattr(m3, "_CLIENT", client_id)
    client, signing, dpop_key, cert = m3._client(world, "bank-c")
    consent = world.bank("bank-c").grant_consent(client_id, ALICE, m3._SCOPE)
    token = m3._access_token(client, signing, dpop_key, cert, consent, ALICE)

    def pay(amount: int, **extra: str) -> tuple[int, dict[str, Any]]:
        body = {**_terms(world, amount), "consent_id": consent, **extra}
        path, jti = "/fdx/v6/payments", f"{client_id}-{amount}-{extra}"
        sent = m3._resource(client, dpop_key, token, "POST", path, cert, jti, json=body)
        return sent.status_code, dict(sent.json())

    return pay


@pytest.mark.parametrize("client_id", AGENTS)
def test_agentic_psps_need_step_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client_id: str
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-c")
    pay = _psp(world, client_id, monkeypatch)
    claims: list[dict[str, str]] = [{}, {"via": "app"}, {"via": "psp"}, {"initiated_via": "app"}]
    for claim in claims:
        status, body = pay(STEP_UP, **claim)
        assert (status, body["status"], body["reasonCode"]) == (201, "PENDING_APPROVAL", "STEP")
    assert bank.available(DEBTOR) == OPENING
    assert pay(STEP_UP - 1)[1]["status"] == "COMPLETED"
    assert {row["initiated_via"] for row in bank.books.payments_rows()} == {"agent"}


@pytest.mark.parametrize("client_id", AGENTS)
def test_agentic_psps_get_the_agent_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client_id: str
) -> None:
    pay = _psp(_world(tmp_path), client_id, monkeypatch)
    assert pay(AGENT_LIMIT)[1]["status"] == "PENDING_APPROVAL"
    over = pay(AGENT_LIMIT + 1)[1]
    assert (over["status"], over["reasonCode"]) == ("REJECTED", "AM02")


def test_other_psps_are_not_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world(tmp_path)
    pay = _psp(world, "psp-agg", monkeypatch)
    assert pay(LIMIT, via="agent")[1]["status"] == "COMPLETED"
    [row] = world.bank("bank-c").books.payments_rows()
    assert row["initiated_via"] == "psp"


def test_psp_without_a_profile_cannot_pay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world(tmp_path)
    status, body = _psp(world, "psp-unknown", monkeypatch)(1_000)
    assert (status, body.get("code")) == (403, "UNKNOWN_PSP")
    assert world.bank("bank-c").books.payments_rows() == []


@pytest.mark.parametrize("claim", ["app", "agent", "psp", "anything"])
@pytest.mark.parametrize(
    ("header", "status", "label"),
    [(signed_in, "ACSC", ("app", None)), (agent_of, "HELD", ("agent", "run-1"))],
)
def test_the_session_labels_a_payment_in_the_app(
    tmp_path: Path,
    header: Callable[[Bank, str], dict[str, str]],
    status: str,
    label: tuple[str, str | None],
    claim: str,
) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-c")
    sent = TestClient(create_bank_app(bank)).post(
        "/app/v1/payments",
        json={**_terms(world, STEP_UP), "via": claim, "agent_run_id": claim},
        headers=header(bank, ALICE),
    )
    assert sent.json()["txStatus"] == status, sent.text
    [row] = bank.books.payments_rows()
    assert (row["initiated_via"], row["agent_run_id"]) == label
    assert world.check_invariants() == []


def test_unknown_psp_role_stops_the_world(tmp_path: Path, repo_root: Path) -> None:
    """A role the code does not know must not silently count as "not an agent"."""
    config = tmp_path / "config"
    for source in (repo_root / "config").rglob("*.yaml"):
        target = config / source.relative_to(repo_root / "config")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    World(tmp_path / "good", config_dir=config)
    profile = config / "psps" / "psp-agg.yaml"
    raw = yaml.safe_load(profile.read_text(encoding="utf-8"))
    profile.write_text(yaml.safe_dump({**raw, "role": "robot"}), encoding="utf-8")
    with pytest.raises(LedgerError, match=r"psp-agg.*robot"):
        World(tmp_path / "bad", config_dir=config)
