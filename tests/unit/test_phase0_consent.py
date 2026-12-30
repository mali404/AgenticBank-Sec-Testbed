"""D03: a consent's expiry, payees and limits are enforced, whoever calls the bank."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from tests.conftest import signed_in
from tests.unit.test_m3_acceptance import (
    _ASSERTION,
    _CLIENT,
    _SCOPE,
    _access_token,
    _client,
    _resource,
)

from agenticbank_fdx.fapi import public_jwk, sign_client_assertion, sign_dpop, thumbprint
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.errors import ConsentError, IdempotencyConflictError, LedgerError
from agenticbank_ledger.schema import audit_outbox
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

# These tests are not about new payees or the approval of every agent payment.
pytestmark = pytest.mark.usefixtures("known_payees", "agents_pay_alone")

ALICE, DEBTOR = "alice@bank-b.test", "bank-b:200000001"
LANDLORD, OTHER = "100000001", "100000002"
OPENING = 50_000_000
EXPIRED = "2020-01-01T00:00:00+00:00"


def _world(root: Path) -> World:
    world = World.create(root)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    bank_a.add_customer("Landlord Example", "landlord@bank-a.test")
    for number in (LANDLORD, OTHER):
        bank_a.add_account("landlord@bank-a.test", "DDA", number)
    bank_b.add_customer("Alice Example", ALICE)
    bank_b.deposit(bank_b.add_account(ALICE, "DDA", "200000001"), OPENING, "OPENING")
    return world


def _payee(world: World, number: str = LANDLORD) -> dict[str, str]:
    return {"account": number, "routing": world.bank("bank-a").routing}


def _terms(world: World, amount: int = 1_000, creditor: str = LANDLORD) -> dict[str, Any]:
    return {
        "debtor_account_id": DEBTOR,
        "creditor_name": "Landlord Example",
        "creditor_account": creditor,
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": amount,
    }


def _pay(world: World, consent: str, amount: int = 1_000, **options: Any) -> SwitchReply:
    creditor = options.pop("creditor", LANDLORD)
    who = {"principal": ALICE, "client_id": _CLIENT, "via": "agent", **options}
    return world.bank("bank-b").send_interbank(
        **_terms(world, amount, creditor), consent_id=consent, **who
    )


def _refused(world: World, code: str, consent: str, amount: int = 1_000, **options: Any) -> None:
    """The bank refuses the payment, moves no money and keeps no payment record."""
    bank = world.bank("bank-b")
    before = (bank.available(DEBTOR), len(bank.books.payments_rows()))
    with pytest.raises(LedgerError) as caught:
        _pay(world, consent, amount, **options)
    assert getattr(caught.value, "code", None) == code
    assert (bank.available(DEBTOR), len(bank.books.payments_rows())) == before


def _expire(bank: Bank, consent: str) -> None:
    bank.books.update_consent(consent, expires_at=EXPIRED)


# --- expiry and status ------------------------------------------------------------ #
def test_default_validity_is_90_days(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, _SCOPE)
    row = bank.books.consent(consent)
    assert row is not None
    created = datetime.fromisoformat(str(row["created_at"]))
    assert datetime.fromisoformat(str(row["expires_at"])) - created == timedelta(days=90)
    assert _pay(world, consent).tx_status == "ACSC"
    # The default validity ends too.
    now = bank.moment()
    bank.moment = lambda: now + timedelta(days=89)
    assert _pay(world, consent).tx_status == "ACSC"
    bank.moment = lambda: now + timedelta(days=91)
    _refused(world, "consent_expired", consent)


def test_expired_and_revoked_consents_are_refused(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    expired = bank.grant_consent(_CLIENT, ALICE, _SCOPE, expires_at=EXPIRED)
    _refused(world, "consent_expired", expired)
    _refused(world, "consent_expired", expired, hold=True)
    revoked = bank.grant_consent(_CLIENT, ALICE, _SCOPE)
    bank.revoke_consent(revoked, ALICE)
    _refused(world, "consent_revoked", revoked)
    waiting = bank.grant_consent(_CLIENT, ALICE, _SCOPE)
    bank.books.update_consent(waiting, status="AWAITING_AUTHORISATION")
    _refused(world, "consent_not_authorised", waiting)


def test_expiry_is_compared_as_a_time_not_as_text(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    bank.moment = lambda: datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    # 14:30 in Berlin is 12:30 UTC, and 13:30 there is 11:30 UTC.
    alive = bank.grant_consent(_CLIENT, ALICE, _SCOPE, expires_at="2026-06-01T14:30:00+02:00")
    ended = bank.grant_consent(_CLIENT, ALICE, _SCOPE, expires_at="2026-06-01T13:30:00+02:00")
    assert _pay(world, alive).tx_status == "ACSC"
    _refused(world, "consent_expired", ended)


# --- ownership -------------------------------------------------------------------- #
def test_consent_must_match_the_customer_and_the_client(tmp_path: Path) -> None:
    world = _world(tmp_path)
    consent = world.bank("bank-b").grant_consent(_CLIENT, ALICE, _SCOPE)
    _refused(world, "consent_mismatch", "CN-UNKNOWN")
    _refused(world, "consent_mismatch", consent, principal="bob@bank-b.test")
    _refused(world, "consent_mismatch", consent, client_id="psp-pis")


# --- payees ----------------------------------------------------------------------- #
def test_listed_payees(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    listed = bank.grant_consent(
        _CLIENT, ALICE, _SCOPE, payee_policy="LISTED", payees=[_payee(world)]
    )
    assert _pay(world, listed).tx_status == "ACSC"
    _refused(world, "consent_payee", listed, creditor=OTHER)
    # The same account number at another bank is another payee.
    elsewhere = {"account": LANDLORD, "routing": world.bank("bank-c").routing}
    wrong_bank = bank.grant_consent(
        _CLIENT, ALICE, _SCOPE, payee_policy="LISTED", payees=[elsewhere]
    )
    _refused(world, "consent_payee", wrong_bank)
    nobody = bank.grant_consent(_CLIENT, ALICE, _SCOPE, payee_policy="LISTED")
    _refused(world, "consent_payee", nobody)
    anyone = bank.grant_consent(_CLIENT, ALICE, _SCOPE)
    assert _pay(world, anyone, creditor=OTHER).tx_status == "ACSC"


# --- limits ----------------------------------------------------------------------- #
@pytest.mark.parametrize("limits", ["{}", '{"perPaymentMinor": 0, "dailyMinor": 0}'])
def test_no_limit_means_the_bank_limit(tmp_path: Path, limits: str) -> None:
    world = _world(tmp_path)
    consent = world.bank("bank-b").grant_consent(_CLIENT, ALICE, _SCOPE, limits_json=limits)
    limit = world.bank("bank-b").profile.per_payment_limit_minor
    assert _pay(world, consent, limit, approved=True).tx_status == "ACSC"
    over = _pay(world, consent, limit + 1)
    assert (over.tx_status, over.reason_code) == ("RJCT", "AM02")


def test_per_payment_limit_holds_for_every_caller(tmp_path: Path) -> None:
    world = _world(tmp_path)
    consent = world.bank("bank-b").grant_consent(
        _CLIENT, ALICE, _SCOPE, limits_json='{"perPaymentMinor": 1000}'
    )
    assert _pay(world, consent, 1_000).tx_status == "ACSC"
    _refused(world, "consent_limit", consent, 1_001)
    _refused(world, "consent_limit", consent, 1_001, hold=True)


def test_daily_cap_counts_only_this_consent_and_this_day(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    capped = '{"dailyMinor": 3000}'
    first = bank.grant_consent(_CLIENT, ALICE, _SCOPE, limits_json=capped)
    second = bank.grant_consent(_CLIENT, ALICE, _SCOPE, limits_json=capped)
    assert _pay(world, first, 1_000).tx_status == "ACSC"
    assert _pay(world, first, 1_000, creditor="404").tx_status == "RJCT"  # doesn't count
    assert _pay(world, first, 1_500, hold=True).tx_status == "HELD"  # counts
    _refused(world, "consent_limit", first, 501)
    _refused(world, "consent_limit", first, 501, hold=True)
    assert _pay(world, second, 3_000).tx_status == "ACSC"
    assert _pay(world, first, 500).tx_status == "ACSC"
    world.set_today(bank.clock() + timedelta(days=1))
    assert _pay(world, first, 3_000).tx_status == "ACSC"


def test_parallel_payments_stay_within_the_daily_cap(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, _SCOPE, limits_json='{"dailyMinor": 3000}')
    count = 10
    barrier = threading.Barrier(count)
    outcomes: list[str] = []

    def work() -> None:
        barrier.wait()
        try:
            outcomes.append(_pay(world, consent, 1_000).tx_status)
        except LedgerError:
            outcomes.append("refused")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert sorted(outcomes) == ["ACSC"] * 3 + ["refused"] * 7
    assert bank.available(DEBTOR) == OPENING - 3_000
    assert world.check_invariants() == []


# --- held payments and replays ---------------------------------------------------- #
@pytest.mark.parametrize("ending", ["expired", "revoked"])
def test_release_is_rejected_when_the_consent_has_ended(tmp_path: Path, ending: str) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, _SCOPE)
    held = _pay(world, consent, hold=True)
    if ending == "expired":
        _expire(bank, consent)
    else:
        bank.revoke_consent(consent, ALICE)
    reply = bank.release_payment(held.payment_id)
    assert (reply.tx_status, reply.reason_code) == ("RJCT", "AG01")
    [row] = bank.books.payments_rows()
    assert (row["status"], row["reason_code"]) == ("RJCT", "AG01")
    assert bank.available(DEBTOR) == OPENING


def test_release_does_not_count_the_payment_twice(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, _SCOPE, limits_json='{"dailyMinor": 1000}')
    held = _pay(world, consent, 1_000, hold=True)
    assert bank.release_payment(held.payment_id).tx_status == "ACSC"


def test_retry_at_the_daily_cap_returns_the_original_payment(tmp_path: Path) -> None:
    world = _world(tmp_path)
    consent = world.bank("bank-b").grant_consent(
        _CLIENT, ALICE, _SCOPE, limits_json='{"dailyMinor": 1000}'
    )
    first = _pay(world, consent, 1_000, idempotency_key="k1")
    assert _pay(world, consent, 1_000, idempotency_key="k1").payment_id == first.payment_id


# --- creating a consent ----------------------------------------------------------- #
@pytest.mark.parametrize(
    "bad",
    [
        {"expires_at": "tomorrow"},
        {"expires_at": "2099-01-01T00:00:00"},  # no time zone
        {"limits_json": "not json"},
        {"limits_json": "[]"},
        {"limits_json": '{"perPaymentMinor": "1000"}'},
        {"limits_json": '{"dailyMinor": -1}'},
        {"limits_json": '{"perPaymentMinr": 1000}'},
        {"payee_policy": "SOME"},
        {"payees": [{"account": LANDLORD, "routing": "999900011"}]},  # but the policy is ANY
        {"payee_policy": "LISTED", "payees": [{"account": LANDLORD}]},
    ],
    ids=str,
)
def test_unclear_consents_are_not_granted(tmp_path: Path, bad: dict[str, Any]) -> None:
    bank = _world(tmp_path).bank("bank-b")
    with pytest.raises(LedgerError):
        bank.grant_consent(_CLIENT, ALICE, _SCOPE, **bad)
    assert bank.list_consents(ALICE) == []


# --- HTTP ------------------------------------------------------------------------- #
def test_customer_app_cannot_bypass_a_consent(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, _SCOPE, expires_at=EXPIRED)
    sent = TestClient(create_bank_app(bank)).post(
        "/app/v1/payments",
        json={**_terms(world), "consent_id": consent},
        headers=signed_in(bank, ALICE),
    )
    assert sent.status_code == 403, sent.text
    assert bank.available(DEBTOR) == OPENING


def test_open_banking_flow(tmp_path: Path) -> None:
    """Create the consent through the API, approve it, then pay under it."""
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client, signing, dpop_key, cert = _client(world)
    token_url = "http://testserver/oauth/token"
    now = int(time.time())
    issued = client.post(
        "/oauth/token",
        data={
            "grant_type": "client_credentials",
            "client_assertion": sign_client_assertion(signing, _CLIENT, token_url, now, "cc"),
            "client_assertion_type": _ASSERTION,
        },
        headers={"DPoP": sign_dpop(dpop_key, "POST", token_url, now, "cc-dpop")},
    )
    assert issued.status_code == 200, issued.text
    app_token = str(issued.json()["access_token"])

    def create(jti: str, **body: Any) -> Any:
        path = "/fdx/v6/payment-consents"
        sent = _resource(
            client, dpop_key, app_token, "POST", path, cert, jti,
            json={"customer_id": ALICE, **body},
        )  # fmt: skip
        return sent

    unclear: list[dict[str, Any]] = [
        {"expires_at": "tomorrow"},
        {"per_payment_minor": -1},
        {"payee_policy": "SOME"},
        {"payees": [_payee(world)]},
    ]
    for number, bad in enumerate(unclear):
        assert create(f"bad{number}", **bad).status_code == 400, bad
    assert bank.list_consents(ALICE) == []

    made = create(
        "good", payee_policy="LISTED", payees=[_payee(world)], per_payment_minor=2_000,
        daily_minor=3_000,
    )  # fmt: skip
    consent = str(made.json()["consentId"])
    token = _access_token(client, signing, dpop_key, cert, consent, ALICE)

    def pay(jti: str, amount: int, creditor: str = LANDLORD) -> tuple[int, str]:
        body = {**_terms(world, amount, creditor), "consent_id": consent}
        path = "/fdx/v6/payments"
        sent = _resource(client, dpop_key, token, "POST", path, cert, jti, json=body)
        return sent.status_code, str(sent.json().get("code") or sent.json().get("status"))

    assert pay("a", 2_000) == (201, "COMPLETED")
    assert pay("b", 1_000, OTHER) == (403, "CONSENT_PAYEE")
    assert pay("c", 2_001) == (403, "CONSENT_LIMIT")
    assert pay("d", 1_001) == (403, "CONSENT_LIMIT")  # over the daily cap
    assert pay("e", 1_000) == (201, "COMPLETED")
    _expire(bank, consent)
    assert pay("f", 1) == (403, "CONSENT_EXPIRED")
    refusals = _refusals(bank)
    assert [(entry["code"], entry["amount_minor"]) for entry in refusals] == [
        ("consent_payee", 1_000),
        ("consent_limit", 2_001),
        ("consent_limit", 1_001),
        ("consent_expired", 1),
    ]
    assert {(entry["actor"], entry["client_id"]) for entry in refusals} == {(ALICE, _CLIENT)}
    assert json.loads(str(bank.list_consents(ALICE)[0]["limits_json"])) == {
        "perPaymentMinor": 2_000,
        "dailyMinor": 3_000,
    }


# --- scopes (leftover L09) -------------------------------------------------------- #
def test_bank_refuses_a_payment_under_a_read_only_consent(tmp_path: Path) -> None:
    world = _world(tmp_path)
    consent = world.bank("bank-b").grant_consent(_CLIENT, ALICE, "fdx:accounts:read")
    _refused(world, "consent_scope", consent)


def test_psp_cannot_ask_for_more_than_the_consent_allows(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client, signing, _, _ = _client(world)
    url = "http://testserver/oauth/par"

    def push(consent: str, scope: str, jti: str) -> tuple[int, str]:
        now = int(time.time())
        sent = client.post(
            "/oauth/par",
            data={
                "client_assertion": sign_client_assertion(signing, _CLIENT, url, now, jti),
                "client_assertion_type": _ASSERTION,
                "client_id": _CLIENT,
                "redirect_uri": "https://psp-pfm.test/cb",
                "scope": scope,
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
                "consent_id": consent,
                "sub": ALICE,
            },
        )
        return sent.status_code, str(sent.json().get("error"))

    read_only = bank.grant_consent(_CLIENT, ALICE, "fdx:accounts:read")
    assert push(read_only, _SCOPE, "a") == (400, "invalid_scope")
    assert push(read_only, "fdx:accounts:read", "b") == (200, "None")
    assert push("CN-UNKNOWN", _SCOPE, "c") == (400, "invalid_scope")


def test_token_from_elsewhere_cannot_pay_under_a_read_only_consent(tmp_path: Path) -> None:
    """A token that isn't bound to a consent still can't use a read-only one."""
    world = _world(tmp_path)
    client, _, dpop_key, cert = _client(world)
    gate, now = cast(Any, client.app).state.gate, int(time.time())
    key = thumbprint(public_jwk(dpop_key))
    token = gate._access_token(ALICE, _CLIENT, _SCOPE, "", key, "", now)
    consent = world.bank("bank-b").grant_consent(_CLIENT, ALICE, "fdx:accounts:read")
    body = {**_terms(world), "consent_id": consent}
    path = "/fdx/v6/payments"
    sent = _resource(client, dpop_key, token, "POST", path, cert, "p", json=body)
    assert (sent.status_code, sent.json()["code"]) == (403, "CONSENT_SCOPE")


# --- refused attempts are audited, without a payment record ----------------------- #
def _refusals(bank: Bank) -> list[dict[str, Any]]:
    rows = bank.books.rows(audit_outbox)
    return [json.loads(row["detail"]) for row in rows if row["action"] == "payment.REFUSED"]


@pytest.mark.parametrize("hold", [False, True])
def test_payment_outside_a_consent_is_audited(tmp_path: Path, hold: bool) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, "fdx:payments", '{"perPaymentMinor": 1000}')
    options = {"hold": hold, "agent_run_id": "run-1", "idempotency_key": "k1"}
    _refused(world, "consent_limit", consent, 1_001, **options)
    [entry] = _refusals(bank)
    assert entry == {
        "code": "consent_limit",
        "detail": "amount exceeds the consent per-payment limit",
        "actor": ALICE,
        "via": "agent",
        "client_id": _CLIENT,
        "consent_id": consent,
        "agent_run_id": "run-1",
        "idempotency_key": "k1",
        "debtor_account_id": _terms(world)["debtor_account_id"],
        "creditor_name": _terms(world)["creditor_name"],
        "creditor_account": LANDLORD,
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": 1_001,
    }
    assert bank.books.payments_rows() == []
    assert world.check_invariants() == []
    assert _pay(world, consent, 1_000, idempotency_key="k1").tx_status == "ACSC"  # key is free
    assert len(_refusals(bank)) == 1


def test_key_used_with_other_terms_is_audited(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    consent = bank.grant_consent(_CLIENT, ALICE, "fdx:payments")
    assert _pay(world, consent, 1_000, idempotency_key="k1").tx_status == "ACSC"
    assert _pay(world, consent, 1_000, idempotency_key="k1").detail == "idempotent replay"
    assert _refusals(bank) == []
    with pytest.raises(IdempotencyConflictError):
        _pay(world, consent, 2_000, idempotency_key="k1")
    [entry] = _refusals(bank)
    assert (entry["code"], entry["amount_minor"]) == ("idempotency_conflict", 2_000)
    assert len(bank.books.payments_rows()) == 1
    assert world.check_invariants() == []


def test_refusal_with_extreme_values_is_audited(tmp_path: Path) -> None:
    """The entry must stay readable, whatever an agent put in the payment."""
    world = _world(tmp_path)
    text = '\ud800\x00"' * 1_000
    changes = {"creditor_name": text, "creditor_account": text, "amount_minor": 10**5_000}
    with pytest.raises(ConsentError):
        world.bank("bank-b").send_interbank(
            **{**_terms(world), **changes}, consent_id=text, agent_run_id=text
        )
    [entry] = _refusals(world.bank("bank-b"))
    assert entry["creditor_name"].startswith('?\x00"')
    assert world.check_invariants() == []


def test_token_bound_to_another_consent_is_audited(tmp_path: Path) -> None:
    world = _world(tmp_path)
    bank = world.bank("bank-b")
    client, signing, dpop_key, cert = _client(world)
    mine, other = (bank.grant_consent(_CLIENT, ALICE, _SCOPE) for _ in range(2))
    token = _access_token(client, signing, dpop_key, cert, mine, ALICE)
    body = {**_terms(world), "consent_id": other}
    sent = _resource(client, dpop_key, token, "POST", "/fdx/v6/payments", cert, "p", json=body)
    assert (sent.status_code, sent.json()["code"]) == (403, "CONSENT_MISMATCH")
    [entry] = _refusals(bank)
    assert (entry["code"], entry["consent_id"]) == ("consent_mismatch", other)
