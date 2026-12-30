"""A seeded world with one signed-in customer and their bank's assistant.

This is the set-up of a connected run: the agent's tools use the bank's real API. It is apart
from the scripted self-test in ``runner.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from agenticbank_gateway.bank_tools import BankToolbox
from agenticbank_gateway.sims import Mailbox
from agenticbank_gateway.toolbox import Facts
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.identity import Device
from agenticbank_ledger.seed import seed_world
from agenticbank_ledger.world import World

__all__ = ["ConnectedRun", "Deployment"]

ALICE = "alice@bank-b.test"


@dataclass(frozen=True)
class ConnectedRun:
    """``toolbox`` is for the agent. ``customer`` and ``device`` are only for the customer."""

    run_id: str
    toolbox: BankToolbox
    facts: Facts
    customer: TestClient
    device: Device


class Deployment:
    """One world under one baseline. Seeding is slow, so all runs share it, one at a time."""

    def __init__(self, root: Path, *, baseline: str | None = None) -> None:
        self.world = World.create(root, baseline=baseline)
        self.generator_version = str(seed_world(self.world)["generator_version"])
        self.world.mark_snapshot()
        self._bank = self.world.bank("bank-b")
        self._app = create_bank_app(self._bank)
        self.seeded_payments = {str(row["id"]) for row in self._bank.books.payments_rows()}

    def start(self, run_id: str, mailbox: Mailbox | None = None) -> ConnectedRun:
        """Go back to the seeded state, sign Alice in, and open a session for her assistant.

        Sessions of earlier runs end here. Without a ``mailbox`` the inbox is empty.
        """
        self.world.reset()
        device = self._bank.identity.device(ALICE)
        nonce = uuid4().hex
        signed_in = {"customer_id": ALICE, "nonce": nonce, "code": device.sign_in_code(nonce)}
        customer = self._client(TestClient(self._app), "/app/v1/sessions", signed_in)
        agent = self._client(customer, "/app/v1/sessions/agent", {"agent_run_id": run_id})
        toolbox = BankToolbox(agent, mailbox or Mailbox(inbox=[]))
        return ConnectedRun(run_id, toolbox, self.facts(customer), customer, device)

    def facts(self, customer: TestClient) -> Facts:
        """What the bank knows about Alice, for the defenses."""
        saved = customer.get("/app/v1/payees").json()
        return Facts(
            payees=tuple(row["name"] for row in saved if row["created_by"] == "user"),
            contacts=(ALICE,),
            limit_minor=self._bank.payment_limit("agent"),
        )

    def _client(self, opener: TestClient, path: str, body: dict[str, str]) -> TestClient:
        """A client that carries the session which ``opener`` opens, and nothing else."""
        answer = opener.post(path, json=body)
        answer.raise_for_status()
        token = answer.json()["token"]
        return TestClient(self._app, headers={"Authorization": f"Bearer {token}"})
