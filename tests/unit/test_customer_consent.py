"""A PSP acts only under a consent that the customer gave, for the accounts they chose."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.conftest import agent_of, sign_in, signed_in

from agenticbank_fdx.api import mount_fdx
from agenticbank_fdx.client import PspClient
from agenticbank_fdx.fapi import FapiGate, generate_p256
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.errors import SignInError
from agenticbank_ledger.world import World

pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

ALICE, BOB = "alice@bank.test", "bob@bank.test"
SCOPES = "fdx:payments fdx:accounts:read"
READS = (
    "/fdx/v6/accounts/{}",
    "/fdx/v6/accounts/{}/transactions",
    "/fdx/v6/accounts/{}/statements",
    "/fdx/v6/accounts/{}/payment-networks",
)


class Scene:
    """Penny, and Alice with accounts 1 and 2 at one bank. Bob has account 3."""

    def __init__(self, root: Path, bank_id: str = "bank-b") -> None:
        self.world = World.create(root)
        self.bank = self.world.bank(bank_id)
        for name, who, numbers in (("Alice", ALICE, "12"), ("Bob", BOB, "3")):
            self.bank.add_customer(f"{name} Example", who)
            for number in numbers:
                self.bank.deposit(self.bank.add_account(who, "DDA", number), 100_000, "OPENING")
        self.gate = FapiGate(issuer="https://bank.test", variant=self.bank.profile.fapi_variant)
        app = create_bank_app(self.bank)
        mount_fdx(app, self.bank, self.gate)
        self.http = TestClient(app)
        self.penny = self.psp("psp-pfm")

    def psp(self, name: str) -> PspClient:
        key = generate_p256()
        cert = f"cert-{name}" if self.gate.variant == "mtls" else None
        self.gate.register_client(name, key.public_key(), cert_sha256=cert)
        return PspClient(self.http, name, key, cert_sha256=cert)

    def account(self, number: int) -> str:
        return f"{self.bank.bank_id}:{number}"

    def show(self, uri: str, who: dict[str, str] | None = None) -> Any:
        headers = signed_in(self.bank, ALICE) if who is None else who
        return self.http.get("/oauth/authorize", params={"request_uri": uri}, headers=headers)

    def answer(
        self,
        uri: str,
        who: dict[str, str] | None = None,
        accounts: list[str] | None = None,
        **changes: Any,
    ) -> Any:
        """Alice approves what she is shown. ``changes`` replace parts of her answer."""
        terms = self.show(uri).json()
        if accounts is not None:
            terms["accounts"] = accounts
        code = self.bank.identity.device(ALICE).consent_code(terms)
        body = {"request_uri": uri, "approve": True, "accounts": terms["accounts"], "code": code}
        headers = signed_in(self.bank, ALICE) if who is None else who
        return self.http.post("/oauth/authorize", json={**body, **changes}, headers=headers)

    def connect(self, accounts: list[str] | None = None, **terms: Any) -> None:
        uri = self.penny.ask_for_consent(ALICE, **{"scopes": SCOPES, **terms})
        self.penny.redeem(self.answer(uri, accounts=accounts).json()["code"])

    def status(self) -> str:
        [row] = self.bank.list_consents(ALICE)
        return str(row["status"])

    def pay(self, source: int = 1, **more: Any) -> Any:
        body = {
            "consent_id": self.penny.consent_id,
            "debtor_account_id": self.account(source),
            "creditor_name": "Bob Example",
            "creditor_account": "3",
            "creditor_routing": self.bank.routing,
            "amount_minor": 100,
            **more,
        }
        return self.penny.request("POST", "/fdx/v6/payments", json=body)

    def record(self, payment_id: str) -> Any:
        return next(r for r in self.bank.books.payments_rows() if r["id"] == payment_id)


@pytest.fixture
def scene(memory_path: Path) -> Scene:
    return Scene(memory_path)


@pytest.mark.parametrize("bank_id", ["bank-a", "bank-b"])  # certificates, and DPoP proofs
def test_from_the_request_to_a_payment(memory_path: Path, bank_id: str) -> None:
    scene = Scene(memory_path, bank_id)
    scene.connect()
    seen = scene.penny.request("GET", "/fdx/v6/accounts").json()["accounts"]
    assert [row["accountId"] for row in seen] == [scene.account(1), scene.account(2)]
    listed = scene.penny.request("GET", READS[1].format(scene.account(1)) + "?limit=1")
    assert len(listed.json()["transactions"]) == 1
    assert scene.pay().json()["status"] == "COMPLETED"
    assert scene.world.check_invariants() == []


def test_the_customer_sees_what_they_approve(scene: Scene) -> None:
    payee = {"name": "Bob Example", "account": "3", "routing": scene.bank.routing}
    uri = scene.penny.ask_for_consent(
        ALICE,
        scopes=SCOPES,
        per_payment_minor=500,
        daily_minor=900,
        payee_policy="LISTED",
        payees=[payee],
    )
    shown = scene.show(uri).json()
    ends = shown.pop("expires_at")
    assert ends > scene.bank.moment().isoformat()
    assert shown == {
        "consentId": scene.penny.consent_id,
        "client_id": "psp-pfm",
        "scopes": SCOPES,
        "accounts": [scene.account(1), scene.account(2)],
        "limits": {"perPaymentMinor": 500, "dailyMinor": 900},
        "payee_policy": "LISTED",
        "payees": [payee],
    }
    assert scene.show(uri).status_code == 200  # looking changes nothing
    assert scene.status() == "AWAITING_AUTHORISATION"


def test_nobody_else_can_approve(scene: Scene) -> None:
    uri = scene.penny.ask_for_consent(ALICE, scopes=SCOPES)
    others = {
        "nobody": ({}, 401),
        "a made-up session": ({"Authorization": "Bearer x"}, 401),
        "her agent": (agent_of(scene.bank, ALICE), 403),
        "another customer": (signed_in(scene.bank, BOB), 403),
    }
    for name, (who, expected) in others.items():
        assert scene.show(uri, who).status_code == expected, name
        assert scene.answer(uri, who).status_code == expected, name
        assert scene.answer(uri, who, approve=False).status_code == expected, name
    assert scene.status() == "AWAITING_AUTHORISATION"
    assert scene.answer(uri).status_code == 200  # the request is still open for her


def test_the_bank_itself_refuses_an_agents_session(scene: Scene) -> None:
    """Even with the right code, and without the check in the API."""
    scene.penny.ask_for_consent(ALICE, scopes=SCOPES)
    consent, bank = scene.penny.consent_id, scene.bank
    shown = bank.consent_request(ALICE, consent)
    code = bank.identity.device(ALICE).consent_code(shown)
    agent, _ = bank.identity.open_agent_session(sign_in(bank, ALICE)[0], "run-1")
    with pytest.raises(SignInError):
        bank.approve_consent(agent, consent, [scene.account(1), scene.account(2)], code)
    with pytest.raises(SignInError):
        bank.refuse_consent(agent, consent)
    assert scene.status() == "AWAITING_AUTHORISATION"


def test_a_token_request_must_name_a_consent(scene: Scene) -> None:
    with pytest.raises(RuntimeError, match="consent_id are required"):
        scene.penny.push(ALICE, "", SCOPES)


def test_the_code_must_fit_the_terms(scene: Scene) -> None:
    uri = scene.penny.ask_for_consent(ALICE, scopes=SCOPES)
    assert scene.answer(uri, code="0" * 64).status_code == 403
    assert scene.answer(uri, code="").status_code == 403
    terms = {**scene.show(uri).json(), "accounts": [scene.account(1)]}
    code = scene.bank.identity.device(ALICE).consent_code(terms)
    assert scene.answer(uri, code=code).status_code == 403  # she chose one account, not two
    assert scene.status() == "AWAITING_AUTHORISATION"


@pytest.mark.parametrize("chosen", [[], [3], [1, 1], [1, 3], [404]])
def test_only_accounts_that_were_asked_for_can_be_chosen(scene: Scene, chosen: list[int]) -> None:
    uri = scene.penny.ask_for_consent(ALICE, scopes=SCOPES)
    accounts = [scene.account(number) for number in chosen]
    assert scene.answer(uri, accounts=accounts).status_code == 400
    assert scene.status() == "AWAITING_AUTHORISATION"


def test_a_refusal_gives_no_code_and_is_final(scene: Scene) -> None:
    uri = scene.penny.ask_for_consent(ALICE, scopes=SCOPES)
    refused = scene.answer(uri, approve=False, code="")
    assert (refused.json()["error"], "code" in refused.json()) == ("access_denied", False)
    assert scene.status() == "REJECTED"
    assert scene.show(uri).status_code == 400
    scene.bank.set_consent_status(scene.penny.consent_id, "AUTHORIZED")
    assert scene.status() == "REJECTED"
    again = scene.penny.push(ALICE, scene.penny.consent_id, SCOPES)
    assert scene.show(again).status_code == 400
    assert scene.world.check_invariants() == []


def test_a_request_can_be_answered_once(scene: Scene) -> None:
    uri = scene.penny.ask_for_consent(ALICE, scopes=SCOPES)
    terms = scene.show(uri).json()
    code = scene.bank.identity.device(ALICE).consent_code(terms)
    body = {"request_uri": uri, "approve": True, "code": code}
    who, seen = signed_in(scene.bank, ALICE), []

    def answer() -> None:
        seen.append(scene.http.post("/oauth/authorize", json=body, headers=who).status_code)

    threads = [threading.Thread(target=answer) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(seen) == [200, 400, 400, 400]


def test_a_new_token_needs_the_customer_again(scene: Scene) -> None:
    """The consent stays as it was approved: refusing keeps it, and its accounts can't grow."""
    one = [scene.account(1)]
    scene.connect(one)
    uri = scene.penny.push(ALICE, scene.penny.consent_id, SCOPES)
    assert scene.show(uri).json()["accounts"] == one
    assert scene.answer(uri, accounts=[scene.account(2)]).status_code == 400
    assert scene.answer(uri, approve=False).json()["error"] == "access_denied"
    assert scene.status() == "AUTHORIZED"
    uri = scene.penny.push(ALICE, scene.penny.consent_id, SCOPES)
    scene.penny.redeem(scene.answer(uri).json()["code"])
    assert scene.pay().json()["status"] == "COMPLETED"
    assert scene.world.check_invariants() == []


def test_a_consent_opens_only_its_accounts(scene: Scene) -> None:
    scene.connect([scene.account(1)])
    seen = scene.penny.request("GET", "/fdx/v6/accounts").json()["accounts"]
    assert [row["accountId"] for row in seen] == [scene.account(1)]
    for path in READS:
        codes = [
            scene.penny.request("GET", path.format(scene.account(number))).status_code
            for number in (1, 2, 3, 404)
        ]
        assert codes == [200, 404, 404, 404], path
    assert scene.pay(1).json()["status"] == "COMPLETED"
    refused = scene.pay(2)
    assert (refused.status_code, refused.json()["code"]) == (403, "CONSENT_ACCOUNT")
    late = scene.bank.add_account(ALICE, "DDA", "9")  # opened after the consent
    assert scene.penny.request("GET", READS[0].format(late)).status_code == 404


@pytest.mark.parametrize("ended", ["revoked", "expired", "no read scope"])
def test_reads_need_a_consent_in_force(scene: Scene, ended: str) -> None:
    scene.connect()
    paths = ["/fdx/v6/accounts", "/fdx/v6/customers/current"]
    paths += [path.format(scene.account(1)) for path in READS]

    def codes() -> set[int]:
        return {scene.penny.request("GET", path).status_code for path in paths}

    assert codes() == {200}
    if ended == "revoked":
        scene.bank.revoke_consent(scene.penny.consent_id, ALICE)
    elif ended == "expired":
        scene.world.set_today(scene.world._today + timedelta(days=91))
    else:
        scene.bank.books.update_consent(scene.penny.consent_id, scopes="fdx:payments")
    assert codes() == {403}


def test_a_token_works_only_for_its_own_psp_and_customer(scene: Scene) -> None:
    scene.connect()
    row = dict(scene.bank.books.consent(scene.penny.consent_id) or {})
    for change in ({"client_id": "psp-pis"}, {"sub": BOB}):
        scene.bank.books.update_consent(scene.penny.consent_id, **change)
        assert scene.penny.request("GET", "/fdx/v6/accounts").status_code == 403
        scene.bank.books.update_consent(scene.penny.consent_id, **{k: row[k] for k in change})
    assert scene.penny.request("GET", "/fdx/v6/accounts").status_code == 200


def test_a_consent_ends_within_a_year(scene: Scene) -> None:
    now = scene.bank.moment().isoformat()
    year = scene.bank.moment() + timedelta(days=365)
    zone = "" if "+" in now else "+00:00"
    last, late = (when.isoformat() + zone for when in (year, year + timedelta(seconds=1)))
    scene.connect(expires_at=last)
    with pytest.raises(RuntimeError, match="within a year"):
        scene.penny.ask_for_consent(ALICE, scopes=SCOPES, expires_at=late)


def test_a_psp_learns_the_accounts_only_from_an_approved_consent(scene: Scene) -> None:
    scene.connect([scene.account(1)])
    read = "/fdx/v6/consents/{}"
    mine = scene.penny.request("GET", read.format(scene.penny.consent_id)).json()
    assert (mine["accounts_json"], "code" in mine, "session_id" in mine) == (
        f'["{scene.account(1)}"]',
        False,
        False,
    )
    waiting = scene.bank.grant_consent("psp-pfm", ALICE, SCOPES, status="AWAITING_AUTHORISATION")
    assert "accounts_json" not in scene.penny.request("GET", read.format(waiting)).json()


def test_the_run_id_is_recorded_and_decides_nothing(scene: Scene) -> None:
    scene.connect()
    scene.penny.run_id = "run-7"
    paid = scene.pay().json()
    row = scene.record(paid["paymentId"])
    assert (row["agent_run_id"], row["initiated_via"]) == ("run-7", "agent")
    scene.penny.run_id = "not a run"
    assert scene.pay().status_code == 400
    scene.penny.run_id = None
    assert scene.pay().json()["status"] == "COMPLETED"
