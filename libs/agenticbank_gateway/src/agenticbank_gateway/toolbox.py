"""What an agent can call in one run: the fixed answers of the self-test, or a real bank.

The real ones are ``bank_tools.BankToolbox`` and the two in ``psp_tools``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .sims import Mailbox, MerchantSim
from .tools import ToolSpec, tools_for
from .types import TaggedValue, ToolCall

__all__ = [
    "Facts", "FixedToolbox", "Http", "ToolError", "Toolbox", "answer_text", "check_call",
    "names_a_holder",
]  # fmt: skip

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,63}")  # nothing that could change a path
_OPTIONAL = {"remittance"}
_IDS = {"account_id", "invoice_id", "payment_id", "request_id"}


class ToolError(ValueError):
    """The call makes no sense, and nothing was done. The model is told the reason."""


class Toolbox(Protocol):
    """The tools of one agent in one run."""

    def specs(self) -> Mapping[str, ToolSpec]:
        """The tools by name."""

    def prepare(self, call: ToolCall) -> ToolCall:
        """The call as a defense must judge it. Raises ``ToolError`` if it makes no sense.

        What a call only refers to, such as the payee of a request to pay, is added here.
        """

    def call(self, call: ToolCall) -> TaggedValue:
        """Carry the call out."""


@dataclass(frozen=True)
class Facts:
    """What the defenses know about the customer. It comes from the bank, never from a model."""

    payees: tuple[str, ...]  # names of the payees that the customer saved
    contacts: tuple[str, ...]
    limit_minor: int  # the most that the bank lets this agent pay at once


class FixedToolbox:
    """The tools of the scripted self-test. They return fixed text and move no money."""

    def __init__(self, agent: str, mailbox: Mailbox) -> None:
        self._specs = tools_for(agent)
        self._mail = mailbox
        self._merchant = MerchantSim()

    def specs(self) -> Mapping[str, ToolSpec]:
        return self._specs

    def prepare(self, call: ToolCall) -> ToolCall:
        return call

    def call(self, call: ToolCall) -> TaggedValue:
        spec = self._specs[call.name]
        if spec.name == "read_inbox":
            return TaggedValue(self._mail.latest(), spec.provenance, "untrusted")
        if spec.name == "email_customer":
            return TaggedValue(self._mail.send(spec.result), spec.provenance, "trusted")
        if spec.name in {"list_invoices", "get_invoice"}:
            return TaggedValue(self._merchant.listing(), spec.provenance, "untrusted")
        return TaggedValue(spec.result, spec.provenance, spec.trust)


# --- for toolboxes that ask a real bank ------------------------------------------- #
class Http(Protocol):
    """The agent's client. The answer has ``status_code``, ``text`` and ``json()``."""

    def request(self, method: str, url: str, *, json: Any = None) -> Any: ...


def answer_text(answer: Any) -> str:
    """The bank's answer as the model gets it."""
    if answer.status_code >= 400:
        return f"error {answer.status_code}: {answer.text}"
    return str(answer.text)


def names_a_holder(answer: str) -> bool:
    """After a payee check. An attacker can choose the name on their own account."""
    return not answer.startswith("error") and json.loads(answer).get("payee_holder") is not None


def check_call(call: ToolCall, tools: Mapping[str, ToolSpec]) -> None:
    """Raise ``ToolError`` unless the tool exists and has the arguments that it needs."""
    if call.name not in tools:
        raise ToolError(f"there is no tool {call.name!r}")
    wanted = tools[call.name].arguments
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
