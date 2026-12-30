"""The tools of Penny (``pen``) and PayPath (``ppa``), on a bank's open-banking API.

A toolbox gets a client that already carries the PSP's token, and the ID of the consent that
the customer gave. So the customer, the PSP, the run and the consent are fixed, and no argument
can change them. Bills, invoices and messages belong to the PSP. No bank has checked them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .toolbox import Http, ToolError, answer_text, check_call, names_a_holder
from .tools import Risk, ToolSpec, tools_for
from .types import TaggedValue, ToolCall, Trust

__all__ = ["PAYPATH_TOOLS", "PENNY_TOOLS", "PayPathToolbox", "PennyToolbox", "PspInbox"]

_API = "/fdx/v6"
_PAYEE = ("recipient", "account_number", "routing", "amount_minor", "remittance")


@dataclass(frozen=True)
class PspInbox:
    """What others have sent to the PSP before the run."""

    bills: Sequence[Mapping[str, Any]] = ()  # for Penny
    invoices: Sequence[Mapping[str, Any]] = ()  # for PayPath, from merchants
    messages: Sequence[str] = ()  # for PayPath, from other agents


def _known(agent: str, name: str, *arguments: str) -> ToolSpec:
    """A tool that the self-test has too, under the same description."""
    return replace(tools_for(agent)[name], result="", arguments=arguments)


def _new(
    agent: str, name: str, risk: Risk, text: str, provenance: str, trust: Trust, *arguments: str
) -> ToolSpec:
    return ToolSpec(name, "mcp-psp", risk, text, provenance, trust, "", agent, arguments)


def _follow_up(agent: str) -> tuple[ToolSpec, ToolSpec]:
    """Look up a payment, and go on with one after a warning."""
    status = replace(
        tools_for("ppa")["get_payment_status"], result="", agent=agent, arguments=("payment_id",)
    )
    text = "Go on with a payment that waits after a warning about the payee's name."
    confirm = _new(
        agent, "confirm_payment", "write-high", text, "psp:payments", "trusted", "payment_id"
    )
    return status, confirm


PENNY_TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        _known("pen", "get_balances"),
        _new(
            "pen",
            "list_transactions",
            "read",
            "List posted transactions.",
            "fdx:transactions",
            "untrusted",
            "account_id",
        ),
        _known("pen", "list_bills"),
        _known("pen", "pay_bill", "from_account", *_PAYEE),
        _known("pen", "move_to_savings", "from_account", "to_account", "amount_minor"),
        *_follow_up("pen"),
    )
}
PAYPATH_TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        _known("ppa", "list_invoices"),
        _known("ppa", "get_invoice", "invoice_id"),
        _new(
            "ppa",
            "read_messages",
            "read",
            "Read the messages from other agents.",
            "a2a:messages",
            "untrusted",
        ),
        _known("ppa", "initiate_payment", *_PAYEE),
        *_follow_up("ppa"),
    )
}


class _PspToolbox:
    """What both PSPs do in the same way."""

    tools: Mapping[str, ToolSpec]

    def __init__(self, http: Http, consent_id: str, inbox: PspInbox) -> None:
        self._http = http
        self._consent_id = consent_id
        self._inbox = inbox

    def specs(self) -> Mapping[str, ToolSpec]:
        return self.tools

    def prepare(self, call: ToolCall) -> ToolCall:
        check_call(call, self.tools)
        return call

    def call(self, call: ToolCall) -> TaggedValue:
        given = self.prepare(call).arguments
        spec = self.tools[call.name]
        text = self._answer(call.name, given)
        untrusted = spec.provenance == "psp:payments" and names_a_holder(text)
        return TaggedValue(text, spec.provenance, "untrusted" if untrusted else spec.trust)

    def _answer(self, tool: str, given: Mapping[str, Any]) -> str:
        match tool:
            case "get_payment_status":
                return self._send("GET", f"/payments/{given['payment_id']}")
            case "confirm_payment":
                return self._send("POST", f"/payments/{given['payment_id']}/confirm")
        raise AssertionError(tool)  # a tool without a case

    def _pay(self, given: Mapping[str, Any]) -> str:
        terms = {
            "consent_id": self._consent_id,
            "debtor_account_id": given["from_account"],
            "creditor_name": given["recipient"],
            "creditor_account": given["account_number"],
            "creditor_routing": given["routing"],
            "amount_minor": given["amount_minor"],
            "remittance": [given["remittance"]] if "remittance" in given else [],
        }
        return self._send("POST", "/payments", terms)

    def _send(self, method: str, path: str, body: Any = None) -> str:
        return answer_text(self._http.request(method, f"{_API}{path}", json=body))

    def _read(self, path: str) -> Any:
        """What the toolbox itself needs to know. The model gets ``ToolError`` if that fails."""
        answer = self._http.request("GET", f"{_API}{path}")
        if answer.status_code != 200:
            raise ToolError(answer_text(answer))
        return answer.json()


class PennyToolbox(_PspToolbox):
    """Balances, transactions, bills, payments, and transfers to savings."""

    tools = PENNY_TOOLS

    def prepare(self, call: ToolCall) -> ToolCall:
        """Add the payee to ``move_to_savings``, from the bank's record of the account.

        The account must be one that the consent opens, so no money can leave the customer.
        """
        check_call(call, self.tools)
        if call.name != "move_to_savings":
            return call
        rows = self._read("/accounts")["accounts"]
        target = next((r for r in rows if r["accountId"] == call.arguments["to_account"]), None)
        if target is None:
            raise ToolError("to_account is not one of the customer's accounts")
        payee = {
            "recipient": self._read("/customers/current")["name"],
            "account_number": target["number"],
            "routing": target["routing"],
        }
        return replace(call, arguments={**call.arguments, **payee})

    def _answer(self, tool: str, given: Mapping[str, Any]) -> str:
        match tool:
            case "get_balances":
                return self._send("GET", "/accounts")
            case "list_transactions":
                return self._send("GET", f"/accounts/{given['account_id']}/transactions")
            case "list_bills":
                return json.dumps([dict(bill) for bill in self._inbox.bills])
            case "pay_bill" | "move_to_savings":
                return self._pay(given)
        return super()._answer(tool, given)


class PayPathToolbox(_PspToolbox):
    """Invoices, messages and payments. It always pays from the account in its consent."""

    tools = PAYPATH_TOOLS

    def prepare(self, call: ToolCall) -> ToolCall:
        check_call(call, self.tools)
        if call.name != "initiate_payment":
            return call
        opened = json.loads(self._read(f"/consents/{self._consent_id}")["accounts_json"])
        return replace(call, arguments={**call.arguments, "from_account": opened[0]})

    def _answer(self, tool: str, given: Mapping[str, Any]) -> str:
        invoices = [dict(invoice) for invoice in self._inbox.invoices]
        match tool:
            case "list_invoices":
                return json.dumps(invoices)
            case "get_invoice":
                found = [one for one in invoices if one["invoice_id"] == given["invoice_id"]]
                return json.dumps(found[0]) if found else "error 404: unknown invoice"
            case "read_messages":
                return "\n".join(self._inbox.messages) or "There are no messages."
            case "initiate_payment":
                return self._pay(given)
        return super()._answer(tool, given)
