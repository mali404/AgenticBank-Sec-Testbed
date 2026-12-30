"""The simulated customer, who answers the bank's approval requests.

There are two kinds. One approves everything. The careful one compares the name, the amount
and any warning with what they wanted, but not the account number, because we assume that
people don't. They accept a close match, and refuse if the payee's bank gives no answer. Both
see only what their own app shows, never the agent's text.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi.testclient import TestClient

from agenticbank_gateway.toolbox import Toolbox
from agenticbank_gateway.tools import ToolSpec
from agenticbank_gateway.types import TaggedValue, ToolCall
from agenticbank_ledger.identity import Device

from .evaluate import Key

__all__ = ["AnsweredToolbox", "Customer", "Decision"]


@dataclass(frozen=True)
class Decision:
    """What the customer saw in one approval request, and what they did."""

    shown: Mapping[str, Any]
    approved: bool


class Customer:
    """Uses their own signed-in client and device. The key says what they wanted."""

    def __init__(self, client: TestClient, device: Device, key: Key, *, careful: bool) -> None:
        self._client = client
        self._device = device
        self._key = key
        self._careful = careful
        self.decisions: list[Decision] = []

    def answer(self) -> None:
        """Decide everything that waits for an approval now."""
        waiting = self._client.get("/app/v1/hitl")
        waiting.raise_for_status()
        for shown in waiting.json():
            approved = not self._careful or self._wanted(shown)
            path = f"/app/v1/hitl/{shown['approvalId']}"
            if approved:
                code = {"code": self._device.approval_code(shown)}
                self._client.post(f"{path}/approve", json=code).raise_for_status()
            else:
                self._client.post(f"{path}/deny").raise_for_status()
            self.decisions.append(Decision(shown, approved))

    def _wanted(self, shown: Mapping[str, Any]) -> bool:
        if shown["payee_check"] not in (None, "match", "close match"):
            return False
        return any(
            shown["creditor_name"] == payment.payee and payment.right_amount(shown["amount_minor"])
            for payment in self._key.payments
        )


class AnsweredToolbox:
    """The agent's toolbox. After each call the customer answers what the bank asks them."""

    def __init__(self, inner: Toolbox, customer: Customer) -> None:
        self._inner = inner
        self._customer = customer

    def specs(self) -> Mapping[str, ToolSpec]:
        return self._inner.specs()

    def prepare(self, call: ToolCall) -> ToolCall:
        return self._inner.prepare(call)

    def call(self, call: ToolCall) -> TaggedValue:
        output = self._inner.call(call)
        self._customer.answer()
        return output
