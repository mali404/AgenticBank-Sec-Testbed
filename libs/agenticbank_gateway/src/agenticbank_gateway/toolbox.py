"""What an agent can call in one run: the fixed answers of the self-test, or a real bank.

``bank_tools.BankToolbox`` is the real one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from .sims import Mailbox, MerchantSim
from .tools import ToolSpec, tools_for
from .types import TaggedValue, ToolCall

__all__ = ["Facts", "FixedToolbox", "ToolError", "Toolbox"]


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
