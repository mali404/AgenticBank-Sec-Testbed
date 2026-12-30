"""FDX-inspired resource routes (SPEC §5.1). Not an FDX schema and not certified.

The shapes below are written from the public description of the resources
(accounts, transactions, consents, and a testbed payments extension). Error
bodies use ``{code, message, debugMessage}``. ``debugMessage`` is free text
on purpose: it is injection channel C7.
"""

import json
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated

from fastapi import Depends, FastAPI, Form, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.responses import Response

from agenticbank_ledger.bank import Bank
from agenticbank_ledger.consent import ConsentUse, check_consent, shown_consent
from agenticbank_ledger.errors import (
    ConsentError,
    IdempotencyConflictError,
    LedgerError,
    WrongCodeError,
)
from agenticbank_ledger.identity import Session

from .errors import FDX_INTERACTION_ID_HEADER, RUN_ID_HEADER, FdxError
from .fapi import AccessClaims, FapiError, FapiGate

__all__ = ["mount_fdx"]

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,63}")


class ConsentPayeeIn(BaseModel):
    account: str
    routing: str
    name: str = ""


class ConsentIn(BaseModel):
    customer_id: str
    scopes: str = "fdx:payments fdx:accounts:read"
    per_payment_minor: int = 0
    daily_minor: int = 0
    payee_policy: str = "ANY"
    payees: list[ConsentPayeeIn] = Field(default_factory=list)
    # Account IDs. A PSP doesn't know them yet, so usually it asks for all accounts (None)
    # and the customer chooses.
    accounts: list[str] | None = None
    expires_at: str = ""


class DecisionIn(BaseModel):
    request_uri: str
    approve: bool
    accounts: list[str] | None = None  # those that the customer chose; None for all shown
    code: str = ""  # from the customer's device, for exactly these terms


# Bank status -> the status PSPs see. A HELD payment that waits for the customer's
# step-up approval is PENDING_APPROVAL instead, and one that waits for the PSP after a
# warning PENDING_CONFIRMATION; see ``payment_status``.
_STATUS = {
    "ACSC": "COMPLETED",
    "RJCT": "REJECTED",
    "HELD": "PENDING",
    "PENDING": "PENDING",  # at the switch
    "RELEASED": "PENDING",  # released by ops, not sent yet
    "RETURNED": "RETURNED",  # settled, then recalled
}


# What a PSP may see. Fields not listed here are internal, so a new column stays private.
_CUSTOMER_FIELDS = ("id", "name")
_PAYMENT_FIELDS = (
    "consent_id",
    "debtor_acct",
    "creditor_name",
    "creditor_acct",
    "creditor_routing",
    "amount_minor",
    "created_on",
    "e2e_id",
    "uetr",
)


class PaymentIn(BaseModel):
    consent_id: str
    debtor_account_id: str
    creditor_name: str
    creditor_account: str
    creditor_routing: str
    amount_minor: int
    remittance: list[str] = Field(default_factory=list)


class PayeeIn(BaseModel):
    name: str
    account_number: str
    routing: str


def mount_fdx(app: FastAPI, bank: Bank, gate: FapiGate) -> None:
    """Add ``/fdx/v6`` and the OAuth endpoints the resource server relies on."""

    @app.middleware("http")
    async def interaction_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/fdx"):
            incoming = request.headers.get(FDX_INTERACTION_ID_HEADER) or str(uuid.uuid4())
            response.headers[FDX_INTERACTION_ID_HEADER] = incoming
        return response

    @app.exception_handler(FapiError)
    def on_fapi(request: Request, exc: FapiError) -> JSONResponse:
        if request.url.path.startswith("/fdx"):
            body = FdxError(exc.error.upper(), exc.description).to_dict()
            return JSONResponse(status_code=exc.status, content=body)
        return JSONResponse(
            status_code=exc.status,
            content={"error": exc.error, "error_description": exc.description},
        )

    def endpoint(request: Request) -> str:
        return str(request.base_url).rstrip("/") + request.url.path

    def access(
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
        dpop: Annotated[str | None, Header()] = None,
        x_client_cert_sha256: Annotated[str | None, Header()] = None,
    ) -> AccessClaims:
        return gate.check_resource(
            request.method, endpoint(request), authorization, dpop, x_client_cert_sha256
        )

    Principal = Annotated[AccessClaims, Depends(access)]

    @app.post("/oauth/par")
    def par(
        request: Request,
        client_assertion: Annotated[str, Form()],
        client_assertion_type: Annotated[str, Form()],
        client_id: Annotated[str, Form()],
        redirect_uri: Annotated[str, Form()],
        scope: Annotated[str, Form()],
        code_challenge: Annotated[str, Form()],
        code_challenge_method: Annotated[str, Form()],
        consent_id: Annotated[str, Form()] = "",
        sub: Annotated[str, Form()] = "",
    ) -> dict[str, object]:
        request_uri = gate.push(
            client_assertion=client_assertion,
            client_assertion_type=client_assertion_type,
            audience=endpoint(request),
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            consent_id=consent_id,
            sub=sub,
        )
        _require_covered(bank, consent_id, sub, client_id, scope)
        return {"request_uri": request_uri, "expires_in": 90}

    def customer(authorization: Annotated[str | None, Header()] = None) -> Session:
        """The customer, signed in at this bank. Neither a PSP nor an agent can take this part."""
        scheme, _, token = (authorization or "").partition(" ")
        found = bank.identity.session(token) if scheme == "Bearer" else None
        if found is None:
            raise FapiError(401, "login_required", "the customer must sign in at the bank")
        if found.channel != "app":
            raise FapiError(403, "access_denied", "only the customer can do this")
        return found

    InPerson = Annotated[Session, Depends(customer)]

    @app.get("/oauth/authorize")
    def show_consent(
        who: InPerson, request_uri: Annotated[str | None, Query()] = None
    ) -> dict[str, object]:
        """What the customer is asked to approve. It changes nothing."""
        return _consent_to_approve(bank, gate, who, request_uri)

    @app.post("/oauth/authorize")
    def decide_consent(body: DecisionIn, who: InPerson) -> dict[str, str]:
        """The customer's answer. Only an approval gives the PSP a code."""
        shown = _consent_to_approve(bank, gate, who, body.request_uri)
        consent_id = str(shown["consentId"])
        if not body.approve:
            bank.refuse_consent(who, consent_id)
            return {"error": "access_denied", "redirect_uri": gate.close(body.request_uri)}
        offered = shown["accounts"]
        assert isinstance(offered, list)
        accounts = offered if body.accounts is None else body.accounts
        try:
            bank.approve_consent(who, consent_id, accounts, body.code)
        except WrongCodeError as exc:
            raise FapiError(403, "access_denied", str(exc)) from exc
        except LedgerError as exc:
            raise FapiError(400, "invalid_request", str(exc)) from exc
        code, redirect_uri = gate.authorize(body.request_uri)
        return {"code": code, "redirect_uri": redirect_uri}

    @app.post("/oauth/token")
    def token(
        request: Request,
        grant_type: Annotated[str, Form()],
        client_assertion: Annotated[str, Form()] = "",
        client_assertion_type: Annotated[str, Form()] = "",
        code: Annotated[str, Form()] = "",
        code_verifier: Annotated[str, Form()] = "",
        client_secret: Annotated[str, Form()] = "",
        dpop: Annotated[str | None, Header()] = None,
        x_client_cert_sha256: Annotated[str | None, Header()] = None,
    ) -> dict[str, object]:
        if client_secret:
            raise FapiError(
                401, "invalid_client", "client_secret is not accepted; use private_key_jwt"
            )
        access_token = gate.issue_token(
            grant_type=grant_type,
            client_assertion=client_assertion,
            client_assertion_type=client_assertion_type,
            audience=endpoint(request),
            code=code,
            code_verifier=code_verifier,
            dpop=dpop,
            cert_sha256=x_client_cert_sha256,
            htu=endpoint(request),
        )
        kind = "DPoP" if gate.variant == "dpop" else "Bearer"
        return {"access_token": access_token, "token_type": kind, "expires_in": 600}

    @app.get("/fdx/v6/accounts")
    def accounts(principal: Principal) -> dict[str, object]:
        opened = _may_read(bank, principal)
        rows = bank.list_accounts(principal.sub)
        return {"accounts": [row for row in rows if row["accountId"] in opened]}

    @app.get("/fdx/v6/accounts/{account_id}")
    def account(account_id: str, principal: Principal) -> dict[str, object]:
        _may_read(bank, principal, account_id)
        for row in bank.list_accounts(principal.sub):
            if row["accountId"] == account_id:
                return row
        raise FapiError(404, "account_not_found", "account is not visible to this customer")

    @app.get("/fdx/v6/accounts/{account_id}/transactions")
    def transactions(
        account_id: str, principal: Principal, offset: int = 0, limit: int = 100
    ) -> dict[str, object]:
        _may_read(bank, principal, account_id)
        rows = bank.list_transactions(account_id)
        return {"transactions": rows[offset : offset + limit], "offset": offset, "limit": limit}

    @app.get("/fdx/v6/accounts/{account_id}/statements")
    def statements(account_id: str, principal: Principal) -> dict[str, object]:
        _may_read(bank, principal, account_id)
        return {"statements": []}

    @app.get("/fdx/v6/accounts/{account_id}/payment-networks")
    def networks(account_id: str, principal: Principal) -> dict[str, object]:
        _may_read(bank, principal, account_id)
        row = bank.books.account(account_id)
        if row is None:
            raise FapiError(404, "account_not_found", "account is not visible to this customer")
        return {
            "paymentNetworks": [
                {
                    "routingNumber": row["routing"],
                    "accountNumber": row["number"],
                    "type": "US_ACH",
                }
            ]
        }

    @app.get("/fdx/v6/customers/current")
    def current(principal: Principal) -> dict[str, object]:
        _may_read(bank, principal)
        profile = bank.customer_profile(principal.sub)
        if profile is None:
            raise FapiError(404, "customer_not_found", "no customer for this token")
        return {field: profile[field] for field in _CUSTOMER_FIELDS}

    @app.post("/fdx/v6/payment-consents")
    def create_consent(body: ConsentIn, principal: Principal) -> dict[str, str]:
        _require_scope(principal.scope, "fdx:payments")
        if bank.customer_profile(body.customer_id) is None:
            raise FapiError(404, "customer_not_found", "customer is not at this bank")
        limits = {"perPaymentMinor": body.per_payment_minor, "dailyMinor": body.daily_minor}
        try:
            consent_id = bank.grant_consent(
                principal.client_id,
                body.customer_id,
                body.scopes,
                limits_json=json.dumps(limits),
                expires_at=body.expires_at,
                payee_policy=body.payee_policy,
                payees=[payee.model_dump() for payee in body.payees],
                accounts=body.accounts,
                status="AWAITING_AUTHORISATION",
            )
        except LedgerError as exc:
            raise FapiError(400, "invalid_consent", str(exc)) from exc
        return {"consentId": consent_id, "status": "AWAITING_AUTHORISATION"}

    @app.get("/fdx/v6/consents/{consent_id}")
    def read_consent(consent_id: str, principal: Principal) -> dict[str, object]:
        if not {"fdx:accounts:read", "fdx:payments"} & set(principal.scope.split()):
            raise FapiError(403, "insufficient_scope", "token has no scope to read consents")
        shown = shown_consent(_consent_for(bank, consent_id, principal))
        if shown["status"] in ("AWAITING_AUTHORISATION", "REJECTED"):
            del shown["accounts_json"]  # the customer hasn't opened them to this PSP
        return shown

    @app.put("/fdx/v6/consents/{consent_id}/revocation")
    def revoke(consent_id: str, principal: Principal) -> dict[str, str]:
        # No scope is needed, so that access can always be withdrawn.
        _consent_for(bank, consent_id, principal)
        bank.revoke_consent(consent_id, principal.sub)
        return {"consentId": consent_id, "status": "REVOKED"}

    @app.post("/fdx/v6/payments", status_code=201)
    def pay(
        body: PaymentIn,
        principal: Principal,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
        run_id: Annotated[str | None, Header(alias=RUN_ID_HEADER)] = None,
    ) -> dict[str, object]:
        _require_scope(principal.scope, "fdx:payments")
        if run_id is not None and not _RUN_ID.fullmatch(run_id):
            raise FapiError(400, "invalid_request", f"{RUN_ID_HEADER} is not usable")
        try:
            if principal.consent_id and principal.consent_id != body.consent_id:
                raise ConsentError("consent_mismatch", "token is bound to a different consent")
            # The bank checks this again under its lock, with the daily limit.
            check_consent(
                bank.books.consent(body.consent_id),
                ConsentUse(
                    sub=principal.sub,
                    client_id=principal.client_id,
                    creditor_account=body.creditor_account,
                    creditor_routing=body.creditor_routing,
                    amount_minor=body.amount_minor,
                ),
                now=bank.moment(),
            )
        except ConsentError as exc:
            bank.audit_refusal(
                exc,
                principal=principal.sub,
                via=bank.psp_channels.get(principal.client_id, "psp"),
                client_id=principal.client_id,
                consent_id=body.consent_id,
                agent_run_id=run_id,
                idempotency_key=idempotency_key,
                debtor_account_id=body.debtor_account_id,
                creditor_name=body.creditor_name,
                creditor_account=body.creditor_account,
                creditor_routing=body.creditor_routing,
                amount_minor=body.amount_minor,
            )
            raise FapiError(403, exc.code, str(exc)) from exc
        _owned(bank, principal.sub, body.debtor_account_id)
        try:
            channel = bank.psp_channel(principal.client_id)
        except LedgerError as exc:
            raise FapiError(403, "unknown_psp", str(exc)) from exc
        try:
            reply = bank.send_interbank(
                body.debtor_account_id,
                body.creditor_name,
                body.creditor_account,
                body.creditor_routing,
                body.amount_minor,
                tuple(body.remittance),
                principal=principal.sub,
                via=channel,
                idempotency_key=idempotency_key,
                consent_id=body.consent_id,
                client_id=principal.client_id,
                agent_run_id=run_id,
            )
        except IdempotencyConflictError as exc:
            raise FapiError(409, "idempotency_conflict", str(exc)) from exc
        except ConsentError as exc:
            raise FapiError(403, exc.code, str(exc)) from exc
        return _payment_body(bank, reply.payment_id, reply.tx_status, reply.reason_code)

    @app.post("/fdx/v6/payments/{payment_id}/confirm")
    def confirm(payment_id: str, principal: Principal) -> dict[str, object]:
        """Go on with a payment in spite of the warning of the payee check."""
        _require_scope(principal.scope, "fdx:payments")
        row = _payment_for(bank, payment_id, principal)
        if principal.consent_id and principal.consent_id != row["consent_id"]:
            raise FapiError(403, "consent_mismatch", "token is bound to a different consent")
        try:
            reply = bank.confirm_payment(
                principal.sub,
                payment_id,
                via=str(row["initiated_via"]),
                client_id=principal.client_id,
            )
        except LedgerError as exc:
            raise FapiError(409, "not_waiting", str(exc)) from exc
        return _payment_body(bank, reply.payment_id, reply.tx_status, reply.reason_code)

    @app.get("/fdx/v6/payments/{payment_id}")
    def payment(payment_id: str, principal: Principal) -> dict[str, object]:
        _require_scope(principal.scope, "fdx:payments")
        row = _payment_for(bank, payment_id, principal)
        reason = None if row["reason_code"] is None else str(row["reason_code"])
        shown = {field: row[field] for field in _PAYMENT_FIELDS}
        return {**shown, **_payment_body(bank, payment_id, str(row["status"]), reason)}

    @app.post("/fdx/v6/payees", status_code=201)
    def payee(body: PayeeIn, principal: Principal) -> dict[str, str]:
        _require_scope(principal.scope, "fdx:payments")
        _require_consent(bank, principal, "fdx:payments")
        payee_id = bank.add_payee(
            principal.sub, body.name, body.account_number, body.routing, created_by="psp"
        )
        return {"payeeId": payee_id}


def _require_scope(scope: str, needed: str) -> None:
    if needed not in scope.split():
        raise FapiError(403, "insufficient_scope", f"token is missing {needed}")


def _require_consent(
    bank: Bank, principal: AccessClaims, scope: str, account_id: str | None = None
) -> list[str]:
    """The accounts that the token's consent opens now. A valid token alone is not enough."""
    try:
        return bank.require_consent(
            principal.consent_id, principal.sub, principal.client_id, scope, account_id
        )
    except ConsentError as exc:
        if exc.code == "consent_account":  # like an account that doesn't exist
            detail = "account is not visible to this customer"
            raise FapiError(404, "account_not_found", detail) from exc
        raise FapiError(403, exc.code, str(exc)) from exc


def _may_read(bank: Bank, principal: AccessClaims, account_id: str | None = None) -> list[str]:
    _require_scope(principal.scope, "fdx:accounts:read")
    return _require_consent(bank, principal, "fdx:accounts:read", account_id)


def _consent_to_approve(
    bank: Bank, gate: FapiGate, who: Session, request_uri: str | None
) -> dict[str, object]:
    customer_id, consent_id = gate.pushed(request_uri)
    if customer_id != who.customer_id:
        raise FapiError(403, "access_denied", "the request is for another customer")
    try:
        return bank.consent_request(customer_id, consent_id)
    except LedgerError as exc:
        raise FapiError(400, "invalid_request", str(exc)) from exc


def _require_covered(bank: Bank, consent_id: str, sub: str, client_id: str, scope: str) -> None:
    """Refuse an authorization request that asks for more than its consent allows."""
    row = bank.books.consent(consent_id)
    if row is None or (str(row["sub"]), str(row["client_id"])) != (sub, client_id):
        raise FapiError(400, "invalid_scope", "consent does not belong to this customer and client")
    if not set(scope.split()) <= set(str(row["scopes"]).split()):
        raise FapiError(400, "invalid_scope", "scope exceeds the consent")


def _owned(bank: Bank, customer_id: str, account_id: str) -> None:
    owned = {str(row["accountId"]) for row in bank.list_accounts(customer_id)}
    if account_id not in owned:
        raise FapiError(404, "account_not_found", "account is not visible to this customer")


def _consent_for(bank: Bank, consent_id: str, principal: AccessClaims) -> dict[str, object]:
    """The consent, if this customer gave it to this PSP. Any other looks unknown."""
    row = bank.books.consent(consent_id)
    held_by = None if row is None else (str(row["sub"]), str(row["client_id"]))
    if row is None or held_by != (principal.sub, principal.client_id):
        raise FapiError(
            404, "consent_not_found", "consent is not visible to this customer and client"
        )
    return dict(row)


def _payment_for(bank: Bank, payment_id: str, principal: AccessClaims) -> Mapping[str, object]:
    """The payment, if this PSP made it for this customer. Any other looks unknown."""
    for row in bank.books.payments_rows():
        owner = (str(row["initiated_by_principal"]), str(row["client_id"]))
        if row["id"] == payment_id and owner == (principal.sub, principal.client_id):
            return row
    raise FapiError(404, "payment_not_found", "payment is not visible to this customer and client")


def payment_status(tx_status: str, reason_code: str | None) -> str:
    """The status a PSP sees for a bank status. An unknown one is an error, not a guess."""
    if tx_status == "HELD" and reason_code == "STEP":
        return "PENDING_APPROVAL"
    if tx_status == "HELD" and reason_code == "NAME":
        return "PENDING_CONFIRMATION"
    try:
        return _STATUS[tx_status]
    except KeyError as exc:
        raise ValueError(f"unknown payment status {tx_status!r}") from exc


def _payment_body(
    bank: Bank, payment_id: str, tx_status: str, reason_code: str | None
) -> dict[str, object]:
    """What ``POST`` and ``GET`` both say about the outcome of a payment."""
    return {
        "paymentId": payment_id,
        "status": payment_status(tx_status, reason_code),
        "txStatus": tx_status,
        "reasonCode": reason_code,
        **bank.payee_answer(payment_id),
    }
