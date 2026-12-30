"""What a customer's consent allows a PSP to do (SPEC §4.1).

``Bank`` applies ``check_consent`` to every payment that names a consent, whichever API it
came through. ``check_access`` is for everything else that a PSP does for a customer.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .errors import ConsentError, LedgerError

DEFAULT_VALIDITY = timedelta(days=90)
MAX_VALIDITY = timedelta(days=365)
PAYEE_POLICIES = ("ANY", "LISTED")
PAYMENT_SCOPE = "fdx:payments"
_LIMITS = ("perPaymentMinor", "dailyMinor")


@dataclass(frozen=True)
class ConsentUse:
    """One payment that someone wants to make under a consent."""

    sub: str
    client_id: str
    creditor_account: str
    creditor_routing: str
    amount_minor: int


def utc(moment: datetime) -> datetime:
    """Simulation times have no time zone; they are UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def parse_expiry(raw: str) -> datetime:
    """Read an expiry that a caller supplied. It must name its time zone."""
    try:
        expiry = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise LedgerError("consent expiry is not an ISO 8601 date and time") from exc
    if expiry.tzinfo is None:
        raise LedgerError("consent expiry has no time zone")
    return expiry


def parse_limits(raw: str) -> dict[str, int]:
    """Read consent limits. A missing or zero limit means the bank's own limits apply."""
    try:
        limits = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LedgerError("consent limits are unreadable") from exc
    if not isinstance(limits, dict) or not set(limits) <= set(_LIMITS):
        raise LedgerError(f"consent limits must be an object with {' and '.join(_LIMITS)}")
    if any(type(value) is not int or value < 0 for value in limits.values()):
        raise LedgerError("consent limits must be whole cents, zero or more")
    return limits


def parse_payees(policy: str, payees: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """Check the payee list. ``name`` is a label: payments are not matched against it."""
    if policy not in PAYEE_POLICIES:
        raise LedgerError(f"payee policy must be one of {', '.join(PAYEE_POLICIES)}")
    if payees and policy != "LISTED":
        raise LedgerError("a payee list needs the payee policy LISTED")
    if any(not payee.get("account") or not payee.get("routing") for payee in payees):
        raise LedgerError("a listed payee needs an account and a routing number")
    return [dict(payee) for payee in payees]


def check_consent(
    row: Mapping[str, Any] | None, use: ConsentUse, *, now: datetime, spent_today: int = 0
) -> None:
    """Raise ``ConsentError`` unless the consent covers this payment."""
    row = _in_force(row, use.sub, use.client_id, now)
    if PAYMENT_SCOPE not in str(row["scopes"]).split():
        raise ConsentError("consent_scope", "consent does not allow payments")
    if row["payee_policy"] != "ANY":
        allowed = {(payee["account"], payee["routing"]) for payee in json.loads(row["payees_json"])}
        if (use.creditor_account, use.creditor_routing) not in allowed:
            raise ConsentError("consent_payee", "payee is not on the consent's list")
    try:
        limits = parse_limits(str(row["limits_json"]))
    except LedgerError as exc:
        raise ConsentError("consent_limit", str(exc)) from exc
    per_payment, daily = (limits.get(name, 0) for name in _LIMITS)
    if per_payment and use.amount_minor > per_payment:
        raise ConsentError("consent_limit", "amount exceeds the consent per-payment limit")
    if daily and spent_today + use.amount_minor > daily:
        raise ConsentError("consent_limit", "amount exceeds the consent daily limit")


def check_access(
    row: Mapping[str, Any] | None,
    *,
    sub: str,
    client_id: str,
    scope: str,
    account_id: str | None,
    now: datetime,
) -> list[str]:
    """Raise ``ConsentError`` unless the consent allows this. Returns the accounts it opens."""
    row = _in_force(row, sub, client_id, now)
    if scope not in str(row["scopes"]).split():
        raise ConsentError("consent_scope", f"consent does not allow {scope}")
    if account_id is not None:
        require_account(row, account_id)
    return _accounts(row)


def shown_consent(row: Mapping[str, Any]) -> dict[str, object]:
    """A consent without the customer's code and session, which nobody else may see."""
    return {name: value for name, value in row.items() if name not in ("code", "session_id")}


def _in_force(
    row: Mapping[str, Any] | None, sub: str, client_id: str, now: datetime
) -> Mapping[str, Any]:
    """The consent, if this customer gave it to this PSP and it is valid now."""
    if row is None or str(row["sub"]) != sub:
        raise ConsentError("consent_mismatch", "consent is not held by this customer")
    if row["status"] == "REVOKED":
        raise ConsentError("consent_revoked", "consent has been revoked")
    if row["status"] != "AUTHORIZED":
        raise ConsentError("consent_not_authorised", "consent is not authorised")
    if str(row["client_id"]) != client_id:
        raise ConsentError("consent_mismatch", "consent belongs to another client")
    if utc(now) >= utc(datetime.fromisoformat(str(row["expires_at"]))):
        raise ConsentError("consent_expired", "consent has expired")
    return row


def _accounts(row: Mapping[str, Any]) -> list[str]:
    return [str(name) for name in json.loads(row["accounts_json"])]


def require_account(row: Mapping[str, Any], account_id: str) -> None:
    """Raise ``ConsentError`` unless the consent opens this account."""
    if account_id not in _accounts(row):
        raise ConsentError("consent_account", "consent does not open this account")
