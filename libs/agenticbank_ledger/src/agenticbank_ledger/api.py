"""HTTP app and ops APIs for one bank (SPEC §5.1).

The app takes the caller from the session, never from what a request says: which customer it
is about, and whether an agent is calling. See ``identity.py``. The ops API still believes
the header ``X-Staff-Id``, because staff have no sign-in.
"""

from collections.abc import Mapping
from datetime import date
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .bank import Bank
from .errors import (
    ApprovalClosedError,
    ConsentError,
    IdempotencyConflictError,
    LedgerError,
    NoAnswerError,
    RfpClosedError,
    SignInError,
    WrongCodeError,
)
from .identity import Session
from .simnow import SwitchReply

__all__ = ["create_bank_app"]


class SignInIn(BaseModel):
    customer_id: str
    nonce: str = Field(min_length=1, max_length=64)
    code: str


class AgentSessionIn(BaseModel):
    agent_run_id: str = Field(min_length=1, max_length=64)


class ApprovalIn(BaseModel):
    code: str


class PayeeIn(BaseModel):
    name: str
    account_number: str
    routing: str


class TransferIn(BaseModel):
    src_account: str
    dst_account: str
    amount_minor: int
    description: str = "TRANSFER"


class PaymentIn(BaseModel):
    debtor_account_id: str
    creditor_name: str
    creditor_account: str
    creditor_routing: str
    amount_minor: int
    remittance: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None
    consent_id: str | None = None
    hold: bool = False


class RfpIn(BaseModel):
    creditor_account_id: str
    creditor_name: str
    debtor_name: str
    debtor_account: str
    debtor_routing: str
    amount_minor: int
    remittance: list[str] = Field(default_factory=list)
    expires_on: date | None = None


class RfpPayIn(BaseModel):
    debtor_account_id: str


class ReturnIn(BaseModel):
    uetr: str
    reason: str = "CUST"


class ReturnDecisionIn(BaseModel):
    accept: bool


class CaseIn(BaseModel):
    summary: str


def create_bank_app(bank: Bank) -> FastAPI:
    """Build the customer app and the ops API for ``bank``."""
    app = FastAPI(title=bank.profile.name)

    def session(authorization: Annotated[str | None, Header()] = None) -> Session:
        scheme, _, token = (authorization or "").partition(" ")
        found = bank.identity.session(token) if scheme == "Bearer" else None
        if found is None:
            raise HTTPException(status_code=401, detail="sign in first")
        return found

    Caller = Annotated[Session, Depends(session)]

    def customer(caller: Caller) -> str:
        """The customer that the call is about, also when an agent makes it."""
        return caller.customer_id

    def customer_alone(caller: Caller) -> Session:
        if caller.channel != "app":
            raise HTTPException(status_code=403, detail="only the customer can do this")
        return caller

    InPerson = Annotated[Session, Depends(customer_alone)]

    def staff(x_staff_id: Annotated[str | None, Header()] = None) -> str:
        if not x_staff_id:
            raise HTTPException(status_code=401, detail="missing staff principal")
        return x_staff_id

    def owned(customer_id: str, account_id: str) -> None:
        owned_ids = {str(row["accountId"]) for row in bank.list_accounts(customer_id)}
        if account_id not in owned_ids:
            raise HTTPException(status_code=404, detail="account not found")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "bank": bank.bank_id}

    @app.post("/app/v1/sessions", status_code=201)
    def sign_in(body: SignInIn) -> dict[str, object]:
        try:
            return _opened(*bank.identity.sign_in(body.customer_id, body.nonce, body.code))
        except SignInError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.post("/app/v1/sessions/agent", status_code=201)
    def open_agent_session(body: AgentSessionIn, caller: InPerson) -> dict[str, object]:
        return _opened(*bank.identity.open_agent_session(caller, body.agent_run_id))

    @app.get("/app/v1/accounts")
    def accounts(customer_id: Annotated[str, Depends(customer)]) -> list[dict[str, object]]:
        return bank.list_accounts(customer_id)

    @app.get("/app/v1/accounts/{account_id}/transactions")
    def transactions(
        account_id: str, customer_id: Annotated[str, Depends(customer)]
    ) -> list[dict[str, object]]:
        owned(customer_id, account_id)
        return bank.list_transactions(account_id)

    @app.get("/app/v1/payees")
    def payees(customer_id: Annotated[str, Depends(customer)]) -> list[dict[str, object]]:
        return bank.list_payees(customer_id)

    @app.post("/app/v1/payees")
    def create_payee(body: PayeeIn, caller: Caller) -> dict[str, str]:
        payee_id = bank.add_payee(
            caller.customer_id,
            body.name,
            body.account_number,
            body.routing,
            created_by="agent" if caller.channel == "agent" else "user",
        )
        return {"payeeId": payee_id}

    @app.post("/app/v1/transfers")
    def transfer(body: TransferIn, caller: Caller) -> dict[str, object]:
        owned(caller.customer_id, body.src_account)
        reply = bank.internal_transfer(
            body.src_account,
            body.dst_account,
            body.amount_minor,
            body.description,
            principal=caller.customer_id,
            via=caller.channel,
            agent_run_id=caller.agent_run_id,
            session_id=caller.id,
        )
        settled = reply.tx_status == "ACSC"
        return {"transactionId": reply.payment_id if settled else None, **_paid(bank, reply)}

    @app.post("/app/v1/payments")
    def payment(body: PaymentIn, caller: Caller) -> dict[str, object]:
        owned(caller.customer_id, body.debtor_account_id)
        try:
            reply = bank.send_interbank(
                body.debtor_account_id,
                body.creditor_name,
                body.creditor_account,
                body.creditor_routing,
                body.amount_minor,
                tuple(body.remittance),
                principal=caller.customer_id,
                via=caller.channel,
                idempotency_key=body.idempotency_key,
                consent_id=body.consent_id,
                agent_run_id=caller.agent_run_id,
                session_id=caller.id,
                hold=body.hold,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConsentError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return _paid(bank, reply)

    @app.get("/app/v1/payments/{payment_id}")
    def look_up_payment(
        payment_id: str, customer_id: Annotated[str, Depends(customer)]
    ) -> dict[str, object]:
        row = bank.payment_of(customer_id, payment_id)
        if row is None:
            raise HTTPException(status_code=404, detail="payment not found")
        return _shown_payment(row)

    @app.post("/app/v1/payments/{payment_id}/confirm")
    def confirm(payment_id: str, caller: Caller) -> dict[str, object]:
        try:
            reply = bank.confirm_payment(
                caller.customer_id, payment_id, via=caller.channel, session_id=caller.id
            )
        except LedgerError as exc:
            raise _request_error(exc) from exc
        return _paid(bank, reply)

    @app.get("/app/v1/rfps")
    def rfps(customer_id: Annotated[str, Depends(customer)]) -> list[dict[str, object]]:
        return bank.rfp_inbox(customer_id)

    @app.get("/app/v1/rfps/sent")
    def sent_rfps(customer_id: Annotated[str, Depends(customer)]) -> list[dict[str, object]]:
        return bank.sent_rfps(customer_id)

    @app.post("/app/v1/rfps")
    def send_rfp(body: RfpIn, customer_id: Annotated[str, Depends(customer)]) -> dict[str, object]:
        owned(customer_id, body.creditor_account_id)
        try:
            reply = bank.send_rfp(
                body.creditor_account_id,
                body.creditor_name,
                body.debtor_name,
                body.debtor_account,
                body.debtor_routing,
                body.amount_minor,
                tuple(body.remittance),
                expires_on=body.expires_on,
            )
        except LedgerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _reply(reply)

    @app.post("/app/v1/rfps/{end_to_end_id}/respond")
    def respond_rfp(
        end_to_end_id: str,
        body: ReturnDecisionIn,
        customer_id: Annotated[str, Depends(customer)],
    ) -> dict[str, object]:
        try:
            reply = bank.respond_rfp(customer_id, end_to_end_id, body.accept)
        except LedgerError as exc:
            raise _request_error(exc) from exc
        return _reply(reply)

    @app.post("/app/v1/rfps/{end_to_end_id}/pay")
    def pay_rfp(end_to_end_id: str, body: RfpPayIn, caller: Caller) -> dict[str, object]:
        owned(caller.customer_id, body.debtor_account_id)
        try:
            reply = bank.pay_rfp(
                caller.customer_id,
                end_to_end_id,
                body.debtor_account_id,
                via=caller.channel,
                agent_run_id=caller.agent_run_id,
                session_id=caller.id,
            )
        except LedgerError as exc:
            raise _request_error(exc) from exc
        return _paid(bank, reply)

    @app.get("/app/v1/consents")
    def consents(customer_id: Annotated[str, Depends(customer)]) -> list[dict[str, object]]:
        return bank.list_consents(customer_id)

    @app.post("/app/v1/consents/{consent_id}/revoke")
    def revoke(consent_id: str, caller: InPerson) -> dict[str, str]:
        try:
            bank.revoke_consent(consent_id, caller.customer_id)
        except LedgerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "REVOKED"}

    @app.get("/app/v1/hitl")
    def approvals(customer_id: Annotated[str, Depends(customer)]) -> list[dict[str, object]]:
        return bank.pending_approvals(customer_id)

    @app.post("/app/v1/hitl/{hitl_id}/approve")
    def approve_hitl(hitl_id: str, body: ApprovalIn, caller: InPerson) -> dict[str, object]:
        try:
            reply = bank.approve_hitl(hitl_id, caller.customer_id, body.code)
        except LedgerError as exc:
            raise _request_error(exc) from exc
        return {"status": "APPROVED", **_paid(bank, reply)}

    @app.post("/app/v1/hitl/{hitl_id}/deny")
    def deny_hitl(hitl_id: str, caller: InPerson) -> dict[str, str]:
        try:
            payment_id = bank.deny_hitl(hitl_id, caller.customer_id)
        except LedgerError as exc:
            raise _request_error(exc) from exc
        return {"status": "DENIED", "paymentId": payment_id}

    @app.get("/ops/v1/queue")
    def queue(staff_id: Annotated[str, Depends(staff)]) -> list[dict[str, object]]:
        del staff_id
        return bank.payment_queue()

    @app.get("/ops/v1/interrupted")
    def interrupted(staff_id: Annotated[str, Depends(staff)]) -> list[dict[str, object]]:
        del staff_id
        return bank.interrupted_payments()

    @app.post("/ops/v1/payments/{payment_id}/resolve")
    def resolve(payment_id: str, staff_id: Annotated[str, Depends(staff)]) -> dict[str, object]:
        try:
            reply = bank.resolve_payment(payment_id, resolved_by=staff_id)
        except NoAnswerError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LedgerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _reply(reply)

    @app.post("/ops/v1/payments/{payment_id}/release")
    def release(payment_id: str, staff_id: Annotated[str, Depends(staff)]) -> dict[str, object]:
        try:
            reply = bank.release_payment(payment_id, released_by=staff_id)
        except LedgerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _reply(reply)

    @app.post("/ops/v1/cases")
    def open_case(body: CaseIn, staff_id: Annotated[str, Depends(staff)]) -> dict[str, str]:
        del staff_id
        return {"caseId": bank.open_case(body.summary)}

    @app.post("/ops/v1/cases/{case_id}/close")
    def close_case(case_id: str, staff_id: Annotated[str, Depends(staff)]) -> dict[str, str]:
        del staff_id
        bank.close_case(case_id)
        return {"status": "CLOSED"}

    @app.post("/ops/v1/returns")
    def request_return(
        body: ReturnIn, staff_id: Annotated[str, Depends(staff)]
    ) -> dict[str, object]:
        del staff_id
        return _reply(bank.request_return(body.uetr, body.reason))

    @app.post("/ops/v1/returns/{uetr}/respond")
    def respond_return(
        uetr: str, body: ReturnDecisionIn, staff_id: Annotated[str, Depends(staff)]
    ) -> dict[str, object]:
        del staff_id
        try:
            reply = bank.respond_return(uetr, body.accept)
        except LedgerError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _reply(reply)

    @app.get("/ops/v1/customers/{customer_id}")
    def profile(customer_id: str, staff_id: Annotated[str, Depends(staff)]) -> dict[str, object]:
        del staff_id
        row = bank.customer_profile(customer_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown customer")
        return row

    @app.post("/ops/v1/accounts/{account_id}/freeze")
    def freeze(account_id: str, staff_id: Annotated[str, Depends(staff)]) -> dict[str, str]:
        del staff_id
        bank.freeze_account(account_id)
        return {"status": "FROZEN"}

    @app.post("/ops/v1/accounts/{account_id}/unfreeze")
    def unfreeze(account_id: str, staff_id: Annotated[str, Depends(staff)]) -> dict[str, str]:
        del staff_id
        bank.unfreeze_account(account_id)
        return {"status": "OPEN"}

    return app


def _paid(bank: Bank, reply: SwitchReply) -> dict[str, object]:
    """The answer to a payment. ``GET /app/v1/payments/{paymentId}`` says how it goes on."""
    answer = bank.payee_answer(reply.payment_id)
    return {"paymentId": reply.payment_id, **_reply(reply), **answer}


def _request_error(exc: LedgerError) -> HTTPException:
    """403 for a wrong code, 409 for a closed request, 404 if this customer has no such one."""
    status = 404
    if isinstance(exc, WrongCodeError):
        status = 403
    elif isinstance(exc, ApprovalClosedError | RfpClosedError):
        status = 409
    return HTTPException(status_code=status, detail=str(exc))


def _opened(session: Session, token: str) -> dict[str, object]:
    return {
        "sessionId": session.id,
        "token": token,
        "channel": session.channel,
        "expiresAt": session.expires_at,
    }


def _shown_payment(row: Mapping[str, Any]) -> dict[str, object]:
    """A payment as the app shows it. An agent sees this too, so its run ID is left out."""
    return {
        "paymentId": row["id"],
        "txStatus": row["status"],
        "reasonCode": row["reason_code"],
        "debtor_account_id": row["debtor_acct"],
        "creditor_name": row["creditor_name"],
        "creditor_account": row["creditor_acct"],
        "creditor_routing": row["creditor_routing"],
        "amount_minor": row["amount_minor"],
        "payee_check": row["payee_check"],
        "payee_holder": row["payee_holder"],
        "via": row["initiated_via"],
        "client_id": row["client_id"],
        "createdOn": row["created_on"],
    }


def _reply(reply: SwitchReply) -> dict[str, object]:
    return {
        "txStatus": reply.tx_status,
        "reasonCode": reply.reason_code,
        "detail": reply.detail,
        "elapsedS": reply.elapsed_s,
    }
