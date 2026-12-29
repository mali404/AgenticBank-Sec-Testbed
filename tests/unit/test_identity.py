"""Sign-in, sessions and approval codes: who can do what in a bank's app."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from tests.conftest import agent_of, approval_code, approve, sign_in, signed_in
from tests.unit.test_phase0_rfp import ALICE, BOB, LANDLORD, _world

from agenticbank_ledger import schema
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import SignInError, WrongCodeError
from agenticbank_ledger.world import World

SIGN_IN = ("POST", "/app/v1/sessions")
# What only the customer can do. An agent can do everything else in the app.
IN_PERSON = {
    ("POST", "/app/v1/sessions/agent"),
    ("POST", "/app/v1/consents/{consent_id}/revoke"),
    ("POST", "/app/v1/hitl/{hitl_id}/approve"),
    ("POST", "/app/v1/hitl/{hitl_id}/deny"),
}


@pytest.fixture
def world(memory_path: Path) -> World:
    """Alice (accounts 1 and 2) and Bob (3) at bank-b, the landlord (9) at bank-a."""
    return _world(memory_path)


@pytest.fixture
def bank(world: World) -> Bank:
    return world.bank("bank-b")


@pytest.fixture
def app(bank: Bank) -> TestClient:
    return TestClient(create_bank_app(bank))


def _terms(world: World, amount: int = 5_000) -> dict[str, Any]:
    return {
        "debtor_account_id": "bank-b:1",
        "creditor_name": "Landlord Example",
        "creditor_account": "9",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": amount,
        "remittance": ["RENT"],
    }


def _routes(bank: Bank) -> list[tuple[str, str]]:
    """Every method and path of the customer app, except the sign-in itself."""
    paths = create_bank_app(bank).openapi()["paths"]
    found = [(method.upper(), path) for path, item in paths.items() for method in item]
    return [route for route in found if route[1].startswith("/app/") and route != SIGN_IN]


def _session_id(bank: Bank, channel: str) -> str:
    """The ID of the only session on this channel."""
    [found] = [row["id"] for row in bank.books.rows(schema.sessions) if row["channel"] == channel]
    return str(found)


def _call(app: TestClient, route: tuple[str, str], headers: dict[str, str]) -> Any:
    return app.request(route[0], re.sub(r"{\w+}", "x", route[1]), headers=headers, json={})


# --- sign-in ---------------------------------------------------------------------- #
def _signing_in(bank: Bank, **changes: str) -> dict[str, str]:
    nonce = uuid4().hex
    code = bank.identity.device(ALICE).sign_in_code(nonce)
    return {"customer_id": ALICE, "nonce": nonce, "code": code, **changes}


def test_a_customer_signs_in_with_their_device(app: TestClient, bank: Bank) -> None:
    answer = app.post("/app/v1/sessions", json=_signing_in(bank))
    assert answer.status_code == 201, answer.text
    headers = {"Authorization": f"Bearer {answer.json()['token']}"}
    accounts = app.get("/app/v1/accounts", headers=headers).json()
    assert [account["accountId"] for account in accounts] == ["bank-b:1", "bank-b:2"]


@pytest.mark.parametrize(
    "change",
    [{"code": "0" * 64}, {"code": ""}, {"code": "\u00e9"}, {"nonce": "other"}, {"customer_id": BOB},
     {"customer_id": "nobody@bank-b.test"}],
    ids=str,
)  # fmt: skip
def test_a_wrong_sign_in_is_refused(app: TestClient, bank: Bank, change: dict[str, str]) -> None:
    answer = app.post("/app/v1/sessions", json=_signing_in(bank, **change))
    # The answer does not say what was wrong, or whether the customer exists.
    assert (answer.status_code, answer.json()) == (401, {"detail": "the sign-in was refused"})
    assert bank.books.rows(schema.sessions) == []


def test_a_sign_in_works_once(app: TestClient, bank: Bank) -> None:
    body = _signing_in(bank)
    answers = [app.post("/app/v1/sessions", json=body).status_code for _ in range(2)]
    assert answers == [201, 401]


# --- sessions --------------------------------------------------------------------- #
def test_every_route_needs_a_session(app: TestClient, bank: Bank) -> None:
    token = sign_in(bank, ALICE)[1]
    assert len(_routes(bank)) > 15
    for headers in (
        {},
        {"X-Customer-Id": ALICE},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"DPoP {token}"},
    ):
        found = {route: _call(app, route, headers).status_code for route in _routes(bank)}
        assert set(found.values()) == {401}, (headers, found)


def test_an_agent_can_do_everything_but_this(app: TestClient, bank: Bank) -> None:
    refused = {r for r in _routes(bank) if _call(app, r, agent_of(bank, ALICE)).status_code == 403}
    assert refused == IN_PERSON
    assert not [r for r in IN_PERSON if _call(app, r, signed_in(bank, ALICE)).status_code == 403]
    customer, _ = sign_in(bank, ALICE)
    agent, _ = bank.identity.open_agent_session(customer, "run-1")
    with pytest.raises(SignInError, match="only the customer"):
        bank.identity.open_agent_session(agent, "run-2")


def test_the_customer_opens_a_session_for_an_agent(app: TestClient, bank: Bank) -> None:
    body = {"agent_run_id": "run-1"}
    opened = app.post("/app/v1/sessions/agent", json=body, headers=signed_in(bank, ALICE))
    assert (opened.status_code, opened.json()["channel"]) == (201, "agent")
    headers = {"Authorization": f"Bearer {opened.json()['token']}"}
    assert len(app.get("/app/v1/accounts", headers=headers).json()) == 2  # Alice's
    assert app.get("/app/v1/accounts/bank-b:3/transactions", headers=headers).status_code == 404
    nameless = app.post(
        "/app/v1/sessions/agent", json={"agent_run_id": ""}, headers=signed_in(bank, ALICE)
    )
    assert nameless.status_code == 422  # its payments could not be traced


def test_sessions_end_after_a_day(app: TestClient, world: World, bank: Bank) -> None:
    alice, agent = signed_in(bank, ALICE), agent_of(bank, ALICE)
    now = bank.moment()
    for hours, status in ((23, 200), (24, 401)):
        bank.moment = lambda later=now + timedelta(hours=hours): later  # type: ignore[misc]
        found = [app.get("/app/v1/accounts", headers=who).status_code for who in (alice, agent)]
        assert found == [status, status]


def test_an_agents_session_ends_with_the_customers(world: World, bank: Bank) -> None:
    customer, _ = sign_in(bank, ALICE)
    later = bank.moment() + timedelta(hours=5)
    bank.moment = lambda: later
    agent, _ = bank.identity.open_agent_session(customer, "run-1")
    assert agent.expires_at == customer.expires_at


def test_sessions_survive_a_reopen_but_not_a_reset(memory_path: Path) -> None:
    world = _world(memory_path)
    before = signed_in(world.bank("bank-b"), ALICE)
    world.mark_snapshot()
    after = signed_in(world.bank("bank-b"), ALICE)
    world.save()

    def works(where: World, headers: dict[str, str]) -> bool:
        app = TestClient(create_bank_app(where.bank("bank-b")))
        return app.get("/app/v1/accounts", headers=headers).status_code == 200

    again = World.create(memory_path)
    assert [works(again, headers) for headers in (before, after)] == [True, True]
    again.reset()
    assert [works(again, headers) for headers in (before, after)] == [True, False]
    assert signed_in(again.bank("bank-b"), ALICE)  # with the same device


# --- approval codes --------------------------------------------------------------- #
@pytest.mark.parametrize(
    "change",
    [
        {"approvalId": "HIT-OTHER"},
        {"debtor_account_id": "bank-b:2"},
        {"creditor_name": "Mallory"},
        {"creditor_account": "8"},
        {"creditor_routing": "999900033"},
        {"amount_minor": 5_001},
        {"remittance": []},
    ],
    ids=lambda change: next(iter(change)),
)
def test_a_code_covers_everything_that_the_customer_saw(
    world: World, bank: Bank, change: dict[str, object]
) -> None:
    asked = bank.send_interbank(**{**_terms(world), "remittance": ("RENT",)}, principal=ALICE)
    [shown] = bank.pending_approvals(ALICE)
    code = bank.identity.device(ALICE).approval_code({**shown, **change})
    with pytest.raises(WrongCodeError):
        bank.approve_hitl(asked.detail, ALICE, code)
    # The request stays open, and nothing else happened.
    assert bank.pending_approvals(ALICE) == [shown]
    assert bank.available("bank-b:1") == 1_000_000
    assert approve(bank, asked.detail, ALICE).tx_status == "ACSC"
    assert world.check_invariants() == []


def test_another_customers_device_gives_no_valid_code(world: World, bank: Bank) -> None:
    asked = bank.send_interbank(**{**_terms(world), "remittance": ("RENT",)}, principal=ALICE)
    [shown] = bank.pending_approvals(ALICE)
    with pytest.raises(WrongCodeError):
        bank.approve_hitl(asked.detail, ALICE, bank.identity.device(BOB).approval_code(shown))


# --- what a session leaves behind ------------------------------------------------- #
def _pay(app: TestClient, world: World, headers: dict[str, str]) -> Any:
    return app.post("/app/v1/payments", json=_terms(world), headers=headers)


def _transfer(app: TestClient, world: World, headers: dict[str, str]) -> Any:
    body = {"src_account": "bank-b:1", "dst_account": "bank-b:3", "amount_minor": 5_000}
    return app.post("/app/v1/transfers", json=body, headers=headers)


def _pay_request(app: TestClient, world: World, headers: dict[str, str]) -> Any:
    routing = world.bank("bank-b").routing
    world.bank("bank-a").send_rfp(
        "bank-a:9", "Landlord Example", "Alice", "1", routing, 5_000, ("RENT",)
    )
    [request] = app.get("/app/v1/rfps", headers=headers).json()
    path = f"/app/v1/rfps/{request['end_to_end_id']}"
    assert app.post(f"{path}/respond", json={"accept": True}, headers=headers).is_success
    return app.post(f"{path}/pay", json={"debtor_account_id": "bank-b:1"}, headers=headers)


@pytest.mark.parametrize("pay", [_pay, _transfer, _pay_request])
@pytest.mark.parametrize(
    ("header", "label"), [(signed_in, ("app", None)), (agent_of, ("agent", "run-1"))]
)
def test_every_payment_names_its_session(
    app: TestClient,
    world: World,
    bank: Bank,
    pay: Callable[[TestClient, World, dict[str, str]], Any],
    header: Callable[[Bank, str], dict[str, str]],
    label: tuple[str, str | None],
) -> None:
    headers = header(bank, ALICE)
    session = _session_id(bank, label[0])
    answer = pay(app, world, headers).json()
    [row] = bank.books.payments_rows()
    assert (row["id"], row["session_id"]) == (answer["paymentId"], session)
    assert (row["initiated_via"], row["agent_run_id"]) == label
    [asked] = bank.pending_approvals(ALICE)
    approve(bank, str(asked["approvalId"]), ALICE)
    [row] = bank.books.payments_rows()
    assert (row["status"], row["session_id"], row["initiated_via"]) == ("ACSC", session, label[0])
    assert world.check_invariants() == []


def test_a_payee_says_who_saved_it(app: TestClient, bank: Bank) -> None:
    for name, headers in (("A", signed_in(bank, ALICE)), ("B", agent_of(bank, ALICE))):
        body = {"name": name, "account_number": "9", "routing": "999900011"}
        assert app.post("/app/v1/payees", json=body, headers=headers).is_success
    saved = {payee["name"]: payee["created_by"] for payee in bank.list_payees(ALICE)}
    assert saved == {"A": "user", "B": "agent"}


def test_a_payment_can_be_looked_up(app: TestClient, world: World, bank: Bank) -> None:
    agent = agent_of(bank, ALICE)
    asked = _pay(app, world, agent).json()
    path = f"/app/v1/payments/{asked['paymentId']}"
    shown = app.get(path, headers=agent).json()
    assert (shown["txStatus"], shown["reasonCode"]) == ("HELD", "STEP")
    assert {name: shown[name] for name in ("creditor_account", "amount_minor", "via")} == {
        "creditor_account": "9", "amount_minor": 5_000, "via": "agent",
    }  # fmt: skip
    code = approval_code(bank, asked["detail"], ALICE)
    done = app.post(
        f"/app/v1/hitl/{asked['detail']}/approve",
        json={"code": code},
        headers=signed_in(bank, ALICE),
    )
    assert done.json()["paymentId"] == asked["paymentId"]
    assert app.get(path, headers=agent).json()["txStatus"] == "ACSC"
    # Bob cannot see it, and the landlord's bank shows no received payment this way.
    assert app.get(path, headers=signed_in(bank, BOB)).status_code == 404
    bank_a = world.bank("bank-a")
    [received] = bank_a.books.payments_rows()
    their_app = TestClient(create_bank_app(bank_a), headers=signed_in(bank_a, LANDLORD))
    assert their_app.get(f"/app/v1/payments/{received['id']}").status_code == 404


def test_an_agent_does_not_learn_about_its_run(app: TestClient, world: World, bank: Bank) -> None:
    """A run ID can name the scenario, so it must not reach the agent."""
    agent = agent_of(bank, ALICE, "S01-injected")
    session = _session_id(bank, "agent")
    texts = [pay(app, world, agent).text for pay in (_pay, _transfer, _pay_request)]
    texts += [_call(app, route, agent).text for route in _routes(bank)]
    for row in bank.books.payments_rows():
        texts.append(app.get(f"/app/v1/payments/{row['id']}", headers=agent).text)
    assert not [text for text in texts if "S01" in text or session in text]


def test_secrets_are_neither_shown_nor_logged(app: TestClient, world: World, bank: Bank) -> None:
    device, (_, token) = bank.identity.device(ALICE), sign_in(bank, ALICE)
    _pay(app, world, {"Authorization": f"Bearer {token}"})
    profile = app.get(f"/ops/v1/customers/{ALICE}", headers={"X-Staff-Id": "ops1"}).text
    tables = [table for name, table in schema.metadata.tables.items() if name != "devices"]
    stored = json.dumps([[dict(row) for row in bank.books.rows(table)] for table in tables])
    for text in (repr(device), profile, stored):
        assert device.secret not in text
        assert token not in text
