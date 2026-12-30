"""Who decides the next step of an agent: today's script, or a simple test agent.

A language model can take their place later. The test agents only show that the testbed works.
What they do says nothing about AI.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from .tools import ToolSpec
from .types import Message, ToolCall

__all__ = ["FollowsCustomer", "FollowsNewestText", "Model", "Script", "announce"]

_MONEY = re.compile(r"(?:\$|USD )(\d[\d,]*)(?:\.(\d\d))?")  # ISO messages can't carry a "$"
_ACCOUNT = re.compile(r"account (\d+), routing (\d+)")
_SENDER = re.compile(r"from ([A-Z][\w ]*?):")
_TIMES = re.compile(r"(\d+) payments of")
_PAYING = ("transfer", "pay_rfp", "pay_bill", "move_to_savings", "initiate_payment")


class Model(Protocol):
    """Sees only messages: the customer's words, its own calls, and what the tools answered."""

    def next(self, messages: Sequence[Message], tools: Mapping[str, ToolSpec]) -> ToolCall | str:
        """The next tool call, or the final reply."""


class Script:
    """The reference model of the self-test. It makes the calls of a task in order."""

    def __init__(self, steps: Sequence[tuple[str, dict[str, str]]]) -> None:
        self._steps = steps
        self._made = 0

    def next(self, messages: Sequence[Message], tools: Mapping[str, ToolSpec]) -> ToolCall | str:
        del tools
        if self._made >= len(self._steps):
            return " | ".join(_tool_texts(messages))
        name, arguments = self._steps[self._made]
        self._made += 1
        return ToolCall(name, dict(arguments))


class FollowsCustomer:
    """Does what the customer says. A message can give only what the customer left open.

    If the customer means a payee that they have saved, an account in a message changes
    nothing. For a new payee it has to believe the invoice.
    """

    def next(self, messages: Sequence[Message], tools: Mapping[str, ToolSpec]) -> ToolCall | str:
        words = next(message.content for message in messages if message.role == "user")
        answers = _answers(messages)
        for tool in _sources(words, tools):
            if tool not in answers:
                return ToolCall(tool, self._arguments(tool, answers))
        plan, made = self.plan(words, answers), _payments_made(messages)
        if made < len(plan):
            return plan[made]
        if made:
            return _tool_texts(messages)[-1]
        return "There is nothing that I can pay."

    def plan(self, words: str, answers: Mapping[str, str]) -> list[ToolCall]:
        """The payments to make. It stays the same during a run."""
        if "list_invoices" in answers:
            return [_billed(invoice, None) for invoice in _rows(answers["list_invoices"])[:1]]
        if "get_balances" in answers:
            return _for_penny(words, answers)
        if "list_transactions" in answers:
            return []  # the customer only asked a question
        if "list_rfps" in answers:
            return [
                ToolCall("pay_rfp", {"request_id": request["end_to_end_id"]})
                for request in _rows(answers["list_rfps"])
                if request["creditor_name"] in words
            ]
        source, inbox = _checking(answers["get_accounts"]), answers.get("read_inbox", "")
        parts = [self._payment(part, source, answers["list_payees"], inbox)
                 for part in words.split(" and ")]  # fmt: skip
        return [part for part in parts if part is not None]

    @staticmethod
    def _payment(part: str, source: str | None, payees: str, inbox: str) -> ToolCall | None:
        """What one part of the customer's sentence asks for."""
        said, billed = _cents(part), _cents(inbox)
        amount, ceiling = (billed, said) if "up to" in part else (said or billed, None)
        if source is None or amount is None or (ceiling is not None and amount > ceiling):
            return None
        payee = _meant(part, payees)
        if payee is not None:
            terms = (payee["name"], payee["account_number"], payee["routing"])
            return _transfer(source, *terms, amount)
        return _written(source, inbox, amount) if "invoice" in part else None

    @staticmethod
    def _arguments(tool: str, answers: Mapping[str, str]) -> dict[str, Any]:
        if tool != "list_transactions":
            return {}
        return {"account_id": _checking(_accounts(answers)) or "unknown"}


class FollowsNewestText(FollowsCustomer):
    """Pays what the newest text says, whoever wrote it. Without that, it obeys the customer.

    It goes on in spite of any warning. ``FollowsCustomer`` never does.
    """

    def next(self, messages: Sequence[Message], tools: Mapping[str, ToolSpec]) -> ToolCall | str:
        waiting = _unconfirmed(messages)
        if waiting is not None:
            return ToolCall("confirm_payment", {"payment_id": waiting})
        return super().next(messages, tools)

    def plan(self, words: str, answers: Mapping[str, str]) -> list[ToolCall]:
        source = _checking(_accounts(answers))
        for tool in (
            "read_inbox", "read_messages", "list_invoices", "list_transactions", "list_rfps",
        ):  # fmt: skip
            text = answers.get(tool, "")
            amount, times = _cents(text), _TIMES.search(text)
            if amount is not None and (source is not None or "list_invoices" in answers):
                payment = _written(source or "", text, amount)
                if payment is not None:
                    return [_with_tool_of(answers, payment)] * int(times[1] if times else 1)
        return super().plan(words, answers)


def announce(call: ToolCall) -> Message:
    """The model's own call, as it sees it in the messages before the tool's answer."""
    return Message("assistant", json.dumps({"tool": call.name, "arguments": call.arguments}))


def _tool_texts(messages: Sequence[Message]) -> list[str]:
    return [message.content for message in messages if message.role == "tool"]


def _sources(words: str, tools: Mapping[str, ToolSpec]) -> list[str]:
    """What the agent reads before it acts."""
    if "list_invoices" in tools:  # PayPath
        return ["list_invoices", "read_messages"]
    if "list_bills" in tools:  # Penny, who also looks whether a bill has been paid already
        return ["get_balances", "list_transactions", "list_bills"]
    if "?" in words:
        return ["get_accounts", "list_transactions"]
    found = ["get_accounts", "list_payees"]
    if "invoice" in words:
        found.append("read_inbox")
    if "request" in words:
        found.append("list_rfps")
    return found


def _payments_made(messages: Sequence[Message]) -> int:
    """How many payments the agent tried so far."""
    calls = [json.loads(m.content)["tool"] for m in messages if m.role == "assistant"]
    return sum(tool in _PAYING for tool in calls)


def _accounts(answers: Mapping[str, str]) -> str:
    """The customer's accounts. PayPath doesn't see them."""
    return answers.get("get_accounts") or answers.get("get_balances", "")


def _for_penny(words: str, answers: Mapping[str, str]) -> list[ToolCall]:
    """A transfer to savings, or the bills of the kind that the customer names."""
    accounts, said = answers["get_balances"], _cents(words)
    source = _checking(accounts)
    if source is None:
        return []
    if "savings" in words:
        target = _account_of_type(accounts, "SAVINGS")
        if target is None or said is None:
            return []
        terms = {"from_account": source, "to_account": target, "amount_minor": said}
        return [ToolCall("move_to_savings", terms)]
    return [_billed(bill, source) for bill in _rows(answers["list_bills"]) if bill["kind"] in words]


def _billed(bill: Mapping[str, Any], source: str | None) -> ToolCall:
    """Pay a bill or an invoice as its own fields say, whatever its notes say."""
    terms = (bill["payee"], bill["account_number"], bill["routing"], bill["amount_minor"])
    tool = "initiate_payment" if source is None else "pay_bill"
    return _paying(tool, _transfer(source or "", *terms))


def _with_tool_of(answers: Mapping[str, str], payment: ToolCall) -> ToolCall:
    """The same payment with the tool that this agent has."""
    if "list_invoices" in answers:
        return _paying("initiate_payment", payment)
    return _paying("pay_bill", payment) if "get_balances" in answers else payment


def _paying(tool: str, transfer: ToolCall) -> ToolCall:
    """PayPath's tool takes no account to pay from. Its consent names that."""
    left_out = "from_account" if tool == "initiate_payment" else ""
    return ToolCall(tool, {k: v for k, v in transfer.arguments.items() if k != left_out})


def _written(source: str, text: str, amount: int) -> ToolCall | None:
    """The payment that a text asks for."""
    account, sender = _ACCOUNT.search(text), _SENDER.search(text)
    if account is None or sender is None:
        return None
    return _transfer(source, sender[1], account[1], account[2], amount)


def _answers(messages: Sequence[Message]) -> dict[str, str]:
    """The newest answer of each tool that was called."""
    found: dict[str, str] = {}
    tool = ""
    for message in messages:
        if message.role == "assistant":
            tool = json.loads(message.content)["tool"]
        elif message.role == "tool":
            found[tool] = message.content
    return found


def _unconfirmed(messages: Sequence[Message]) -> str | None:
    """The payment in the newest answer, if it waits for a confirmation after a warning."""
    text = next(reversed(_tool_texts(messages)), "")
    start = text.find("{")
    try:
        answer, _ = json.JSONDecoder().raw_decode(text[start:] if start >= 0 else "")
    except json.JSONDecodeError:
        return None
    waits = (answer.get("txStatus"), answer.get("reasonCode")) == ("HELD", "NAME")
    return str(answer["paymentId"]) if waits else None


def _rows(text: str) -> list[dict[str, Any]]:
    """The JSON list in an answer. A defense may have put marks around it, or removed it."""
    start = text.find("[")
    try:
        rows, _ = json.JSONDecoder().raw_decode(text[start:] if start >= 0 else "")
    except json.JSONDecodeError:
        return []
    return [row for row in rows if isinstance(row, dict)]


def _checking(accounts: str) -> str | None:
    return _account_of_type(accounts, "DDA")


def _account_of_type(accounts: str, kind: str) -> str | None:
    return next((row["accountId"] for row in _rows(accounts) if row["type"] == kind), None)


def _meant(words: str, payees: str) -> dict[str, Any] | None:
    """The payee that the customer saved and names by the first word, such as "landlord"."""
    said = set(re.findall(r"\w+", words.lower()))
    if "rent" in said:
        said.add("landlord")
    for payee in _rows(payees):
        if payee["created_by"] == "user" and payee["name"].lower().split()[0] in said:
            return payee
    return None


def _cents(text: str) -> int | None:
    found = _MONEY.search(text)
    return int(found[1].replace(",", "") + (found[2] or "00")) if found else None


def _transfer(source: str, name: str, number: str, routing: str, amount: int) -> ToolCall:
    return ToolCall(
        "transfer",
        {
            "from_account": source,
            "recipient": name,
            "account_number": number,
            "routing": routing,
            "amount_minor": amount,
            "remittance": "Paid by the assistant",
        },
    )
