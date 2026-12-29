"""Errors raised by the bank ledgers and the settlement ledger."""

from __future__ import annotations


class LedgerError(Exception):
    """A bank-ledger operation could not be posted."""


class IdempotencyConflictError(LedgerError):
    """An idempotency key was used again with other payment terms."""


class ConsentError(LedgerError):
    """A consent does not cover the payment. ``code`` says why, for the APIs."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class NoAnswerError(LedgerError):
    """The switch did not say what happened to a payment."""


class ApprovalClosedError(LedgerError):
    """An approval request was already decided, or it has expired."""


class SignInError(LedgerError):
    """A session was not opened. The message does not say which part was wrong."""


class WrongCodeError(LedgerError):
    """The customer's device did not give this code for this approval request."""


class RfpClosedError(LedgerError):
    """A request to pay is not in a state that allows this."""


class SettlementError(Exception):
    """A two-phase settlement transfer could not be created, posted or voided."""
