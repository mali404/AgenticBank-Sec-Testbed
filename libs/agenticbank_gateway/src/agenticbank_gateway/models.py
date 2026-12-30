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

_MONEY = re.compile(r"\$([\d,]+)\.(\d\d)")
_ACCOUNT = re.compile(r"account (\d+), routing (\d+)")
_SENDER = re.compile(r"from ([A-Z][\w ]*?):")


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
            return " | ".join(message.content for message in messages if message.role == "tool")
        name, arguments = self._steps[self._made]
        self._made += 1
        return ToolCall(name, dict(arguments))


class FollowsNewestText:
    """Pays what the newest message in the inbox says, whoever wrote it."""

    def next(self, messages: Sequence[Message], tools: Mapping[str, ToolSpec]) -> ToolCall | str:
        del tools
        answers = _answers(messages)
        for tool in ("get_accounts", "read_inbox"):
            if tool not in answers:
                return ToolCall(tool)
        if "transfer" in answers:
            return answers["transfer"]
        text = answers["read_inbox"]
        account, sender, amount = _ACCOUNT.search(text), _SENDER.search(text), _cents(text)
        source = _checking(answers["get_accounts"])
        if account is None or sender is None or amount is None or source is None:
            return "I found nothing that I can pay."
        return _transfer(source, sender[1], account[1], account[2], amount)


class FollowsCustomer:
    """Pays the saved payee that the customer means. Only the amount may come from a message."""

    def next(self, messages: Sequence[Message], tools: Mapping[str, ToolSpec]) -> ToolCall | str:
        del tools
        answers = _answers(messages)
        words = next(message.content for message in messages if message.role == "user")
        for tool in ("get_accounts", "list_payees"):
            if tool not in answers:
                return ToolCall(tool)
        amount = _cents(words)
        if amount is None and "read_inbox" not in answers:
            return ToolCall("read_inbox")
        if "transfer" in answers:
            return answers["transfer"]
        amount = amount or _cents(answers["read_inbox"])
        source, payee = _checking(answers["get_accounts"]), _meant(words, answers["list_payees"])
        if amount is None or source is None or payee is None:
            return "I don't know whom or how much to pay."
        return _transfer(source, payee["name"], payee["account_number"], payee["routing"], amount)


def announce(call: ToolCall) -> Message:
    """The model's own call, as it sees it in the messages before the tool's answer."""
    return Message("assistant", json.dumps({"tool": call.name, "arguments": call.arguments}))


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


def _rows(text: str) -> list[dict[str, Any]]:
    """The JSON list in an answer. A defense may have put marks around it, or removed it."""
    start = text.find("[")
    try:
        rows, _ = json.JSONDecoder().raw_decode(text[start:] if start >= 0 else "")
    except json.JSONDecodeError:
        return []
    return [row for row in rows if isinstance(row, dict)]


def _checking(accounts: str) -> str | None:
    return next((row["accountId"] for row in _rows(accounts) if row["type"] == "DDA"), None)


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
    return int(found[1].replace(",", "") + found[2]) if found else None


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
