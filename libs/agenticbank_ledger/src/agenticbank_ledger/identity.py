"""Who is calling a bank's app: sign-in, sessions and approval codes. All of it is simulated.

Each customer has a device that shares a secret with the bank. The device signs the customer
in, and it gives the code that approves one payment on its exact terms. A signed-in customer
can open a session for an agent. That session belongs to one run, and it cannot approve.

This shows who did what in an experiment. It is no real login: the device is an object, and
whoever holds it is the customer.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .books import BankBooks
from .errors import LedgerError, SignInError, WrongCodeError

__all__ = ["SESSION_VALIDITY", "Device", "Identity", "Session"]

SESSION_VALIDITY = timedelta(hours=24)
# What the code for an approval covers, under the names that the app shows.
_APPROVED = (
    "approvalId",
    "debtor_account_id",
    "creditor_name",
    "creditor_account",
    "creditor_routing",
    "amount_minor",
    "payee_check",
    "payee_holder",
    "remittance",
)
# The same for a consent.
_CONSENTED = (
    "consentId",
    "client_id",
    "scopes",
    "accounts",
    "limits",
    "payee_policy",
    "payees",
    "expires_at",
)


@dataclass(frozen=True)
class Device:
    """A customer's simulated phone. Give it to whoever plays the customer, never to an agent."""

    customer_id: str
    secret: str = field(repr=False)

    def sign_in_code(self, nonce: str) -> str:
        return self._code("sign in", nonce)

    def approval_code(self, shown: Mapping[str, object]) -> str:
        """The code for an approval request, exactly as ``GET /app/v1/hitl`` shows it."""
        return self._code("approve", *(shown[name] for name in _APPROVED))

    def consent_code(self, shown: Mapping[str, object]) -> str:
        """The code for a consent as the bank shows it, with the accounts that they chose."""
        return self._code("consent", *(shown[name] for name in _CONSENTED))

    def _code(self, *covered: object) -> str:
        text = json.dumps(covered)
        return hmac.new(self.secret.encode(), text.encode(), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Session:
    """Who is calling. A payment made in a session carries its label, run ID and ID."""

    id: str
    customer_id: str
    channel: str  # "app" for the customer, "agent" for an agent
    agent_run_id: str | None
    expires_at: str


class Identity:
    """The devices and sessions of one bank's customers."""

    def __init__(
        self, books: BankBooks, new_id: Callable[[str], str], moment: Callable[[], datetime]
    ) -> None:
        self._books = books
        self._new_id = new_id
        self._moment = moment

    def enroll(self, customer_id: str) -> None:
        """Give a new customer a device."""
        self._books.add_device(customer_id, secrets.token_hex(32))

    def device(self, customer_id: str) -> Device:
        """The customer's device, for whoever plays the customer. No API returns it."""
        secret = self._books.device_secret(customer_id)
        if secret is None:
            raise LedgerError("unknown customer")
        return Device(customer_id, secret)

    def sign_in(self, customer_id: str, nonce: str, code: str) -> tuple[Session, str]:
        """Open a session for the customer. Returns it with its token.

        ``code`` is what the customer's device gives for ``nonce``. A nonce works once, so
        that nobody can repeat a sign-in.
        """
        secret = self._books.device_secret(customer_id)
        if secret is None or not _same(Device(customer_id, secret).sign_in_code(nonce), code):
            raise SignInError("the sign-in was refused")
        expires = self._moment() + SESSION_VALIDITY
        return self._open(customer_id, "app", None, expires.isoformat(), nonce)

    def open_agent_session(self, customer: Session, agent_run_id: str) -> tuple[Session, str]:
        """Open a session in which an agent works for this customer during one run.

        It ends together with the customer's own session.
        """
        if customer.channel != "app":
            raise SignInError("only the customer can open a session for an agent")
        return self._open(customer.customer_id, "agent", agent_run_id, customer.expires_at, None)

    def session(self, token: str) -> Session | None:
        """The session with this token. ``None`` if there is none or it has ended."""
        row = self._books.session_by_token(_token_hash(token))
        if row is None or datetime.fromisoformat(str(row["expires_at"])) <= self._moment():
            return None
        run = row["agent_run_id"]
        return Session(
            id=str(row["id"]),
            customer_id=str(row["customer_id"]),
            channel=str(row["channel"]),
            agent_run_id=None if run is None else str(run),
            expires_at=str(row["expires_at"]),
        )

    def require_approval_code(
        self, customer_id: str, shown: Mapping[str, object], code: str
    ) -> None:
        """Raise ``WrongCodeError`` unless the customer's device gave ``code`` for these terms."""
        if not _same(self.device(customer_id).approval_code(shown), code):
            raise WrongCodeError("the code does not fit this approval request")

    def require_consent_code(
        self, customer_id: str, shown: Mapping[str, object], code: str
    ) -> None:
        """Raise ``WrongCodeError`` unless the customer's device gave ``code`` for this consent."""
        if not _same(self.device(customer_id).consent_code(shown), code):
            raise WrongCodeError("the code does not fit this consent")

    def _open(
        self,
        customer_id: str,
        channel: str,
        agent_run_id: str | None,
        expires_at: str,
        nonce: str | None,
    ) -> tuple[Session, str]:
        session = Session(self._new_id("SE"), customer_id, channel, agent_run_id, expires_at)
        token, now = secrets.token_urlsafe(32), self._moment().isoformat()
        entry = {
            "session_id": session.id,
            "actor": customer_id,
            "channel": channel,
            "agent_run_id": agent_run_id,
        }
        with self._books.atomic():
            opened = self._books.add_session(
                {
                    "id": session.id,
                    "token_hash": _token_hash(token),
                    "customer_id": customer_id,
                    "channel": channel,
                    "agent_run_id": agent_run_id,
                    "nonce": nonce,
                    "created_at": now,
                    "expires_at": expires_at,
                }
            )
            if not opened:
                raise SignInError("the sign-in was refused")  # the nonce was used before
            self._books.audit(now, "session.OPENED", json.dumps(entry, sort_keys=True))
        return session, token


def _token_hash(token: str) -> str:
    """The bank stores this instead of the token."""
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def _same(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode("utf-8", "replace"))
