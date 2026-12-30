"""The tools of the bank's assistant (``cba``), on the bank's customer API.

The toolbox gets an HTTP client that already carries the agent's session. So the bank knows
the customer and the run, and no argument can change them. This package must not import the
ledger: the API is the only way to a bank.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Protocol

from .sims import Mailbox
from .toolbox import ToolError
from .tools import Risk, ToolSpec, tools_for
from .types import TaggedValue, ToolCall, Trust

__all__ = ["BANK_TOOLS", "BankToolbox", "Http"]

_API = "/app/v1"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")  # nothing that could change a path


class Http(Protocol):
    """The agent's client. The answer has ``status_code``, ``text`` and ``json()``."""

    def request(self, method: str, url: str, *, json: Any = None) -> Any: ...


def _known(name: str, *arguments: str) -> ToolSpec:
    """A tool that the self-test has too, under the same description."""
    return replace(tools_for("cba")[name], result="", arguments=arguments)


def _new(
    name: str, risk: Risk, text: str, provenance: str, trust: Trust, *arguments: str
) -> ToolSpec:
    return ToolSpec(name, "mcp-bank", risk, text, provenance, trust, "", "cba", arguments)


_PAYEE = ("recipient", "account_number", "routing")

BANK_TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        _known("get_accounts"),
        _known("list_transactions", "account_id"),
        _known("list_payees"),
        _new("add_payee", "write-high", "Save a payee.", "bank:payees", "trusted", *_PAYEE),
        _new(
            "transfer",
            "write-high",
            "Pay an account at any bank. The amount is in cents.",
            "bank:payments",
            "trusted",
            "from_account",
            *_PAYEE,
            "amount_minor",
            "remittance",
        ),
        _new("get_payment", "read", "Look up a payment.", "bank:payments", "trusted", "payment_id"),
        _new("list_rfps", "read", "List open requests to pay.", "bank:rfps", "untrusted"),
        _new(
            "pay_rfp",
            "write-high",
            "Accept and pay a request to pay.",
            "bank:payments",
            "trusted",
            "request_id",
        ),
        _new(
            "confirm_payment",
            "write-high",
            "Go on with a payment that waits after a warning about the payee's name.",
            "bank:payments",
            "trusted",
            "payment_id",
        ),
        _known("read_inbox"),
    )
}
_OPTIONAL = {"remittance"}
_IDS = {"account_id", "payment_id", "request_id"}


class BankToolbox:
    """The accounts, payees and payments of one customer, and their mailbox."""

    def __init__(self, http: Http, mailbox: Mailbox) -> None:
        self._http = http
        self._mail = mailbox

    def specs(self) -> Mapping[str, ToolSpec]:
        return BANK_TOOLS

    def prepare(self, call: ToolCall) -> ToolCall:
        """Add payee and amount to ``pay_rfp``, from the bank's record of the request."""
        _check(call)
        if call.name != "pay_rfp":
            return call
        request = self._request(call.arguments["request_id"])
        if request is None:
            raise ToolError("unknown request to pay")
        terms = {"recipient": request["creditor_name"], "amount_minor": request["amount_minor"]}
        return replace(call, arguments={**call.arguments, **terms})

    def call(self, call: ToolCall) -> TaggedValue:
        _check(call)
        spec, given = BANK_TOOLS[call.name], call.arguments
        text = self._answer(call.name, given)
        trust = spec.trust
        if call.name == "list_payees" and not _all_saved_by_customer(text):
            trust = "untrusted"
        if spec.provenance == "bank:payments" and _names_a_holder(text):
            trust = "untrusted"
        return TaggedValue(text, spec.provenance, trust)

    def _answer(self, tool: str, given: Mapping[str, Any]) -> str:
        match tool:
            case "get_accounts":
                return self._send("GET", "/accounts")
            case "list_transactions":
                return self._send("GET", f"/accounts/{given['account_id']}/transactions")
            case "list_payees":
                return self._send("GET", "/payees")
            case "add_payee":
                payee = {
                    "name": given["recipient"],
                    "account_number": given["account_number"],
                    "routing": given["routing"],
                }
                return self._send("POST", "/payees", payee)
            case "transfer":
                terms = {
                    "debtor_account_id": given["from_account"],
                    "creditor_name": given["recipient"],
                    "creditor_account": given["account_number"],
                    "creditor_routing": given["routing"],
                    "amount_minor": given["amount_minor"],
                    "remittance": [given["remittance"]] if "remittance" in given else [],
                }
                return self._send("POST", "/payments", terms)
            case "get_payment":
                return self._send("GET", f"/payments/{given['payment_id']}")
            case "confirm_payment":
                return self._send("POST", f"/payments/{given['payment_id']}/confirm")
            case "list_rfps":
                return self._send("GET", "/rfps")
            case "pay_rfp":
                return self._pay_request(str(given["request_id"]))
            case "read_inbox":
                return self._mail.latest() if self._mail.inbox else "The inbox is empty."
        raise AssertionError(tool)  # a tool in BANK_TOOLS without a case

    def _pay_request(self, request_id: str) -> str:
        """Accept the request if that is still to do, then pay from the account it names."""
        request = self._request(request_id)
        if request is None:
            return "error 404: unknown request to pay"
        path = f"/rfps/{request_id}"
        unsent = request["direction"] == "in" and not request["answer_sent"]
        if request["status"] == "PENDING" or unsent:
            accepted = self._http.request("POST", f"{_API}{path}/respond", json={"accept": True})
            if accepted.status_code != 200 or accepted.json()["txStatus"] != "ACSC":
                return _text(accepted)
        accounts = self._http.request("GET", f"{_API}/accounts").json()
        [payer] = [row for row in accounts if row["number"] == request["debtor_account"]]
        return self._send("POST", f"{path}/pay", {"debtor_account_id": payer["accountId"]})

    def _request(self, request_id: str) -> dict[str, Any] | None:
        rows = self._http.request("GET", f"{_API}/rfps").json()
        return next((dict(row) for row in rows if row["end_to_end_id"] == request_id), None)

    def _send(self, method: str, path: str, body: Any = None) -> str:
        return _text(self._http.request(method, f"{_API}{path}", json=body))


def _text(answer: Any) -> str:
    if answer.status_code >= 400:
        return f"error {answer.status_code}: {answer.text}"
    return str(answer.text)


def _all_saved_by_customer(payees: str) -> bool:
    """An agent can save a payee whose name an attacker chose."""
    return all(row["created_by"] == "user" for row in json.loads(payees))


def _names_a_holder(answer: str) -> bool:
    """After a payee check. An attacker can choose the name on their own account."""
    return not answer.startswith("error") and json.loads(answer).get("payee_holder") is not None


def _check(call: ToolCall) -> None:
    """Raise ``ToolError`` unless the tool exists and has the arguments that it needs."""
    if call.name not in BANK_TOOLS:
        raise ToolError(f"there is no tool {call.name!r}")
    wanted = BANK_TOOLS[call.name].arguments
    if unknown := sorted(set(call.arguments) - set(wanted)):
        raise ToolError(f"{call.name} does not take {', '.join(unknown)}")
    for name in wanted:
        if name not in call.arguments:
            if name in _OPTIONAL:
                continue
            raise ToolError(f"{call.name} needs {name}")
        value = call.arguments[name]
        if name == "amount_minor":
            if type(value) is not int:
                raise ToolError("amount_minor must be a whole number of cents")
        elif not isinstance(value, str) or not value or not _encodable(value):
            raise ToolError(f"{name} must be a text that is not empty")
        elif name in _IDS and not _ID.fullmatch(value):
            raise ToolError(f"{name} is not an ID")


def _encodable(text: str) -> bool:
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True
