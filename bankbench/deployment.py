"""A seeded world with one signed-in customer and one agent that works for them.

This is the set-up of a connected run: the agent's tools use the bank's real API. It is apart
from the scripted self-test in ``runner.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from agenticbank_fdx.api import mount_fdx
from agenticbank_fdx.client import PspClient
from agenticbank_fdx.fapi import FapiGate, generate_p256
from agenticbank_gateway.bank_tools import BankToolbox
from agenticbank_gateway.psp_tools import PayPathToolbox, PennyToolbox, PspInbox
from agenticbank_gateway.sims import Mailbox
from agenticbank_gateway.toolbox import Facts, Toolbox
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.identity import Device
from agenticbank_ledger.seed import seed_world
from agenticbank_ledger.world import World

__all__ = ["ConnectedRun", "Deployment"]

ALICE = "alice@bank-b.test"
CHECKING, SAVINGS = "bank-b:200000001", "bank-b:200000003"


@dataclass(frozen=True)
class Psp:
    """A PSP whose agent can pay, and the consent that it gets for a run.

    The consent allows any payee and any amount up to the bank's own limits.
    """

    client_id: str
    scopes: str
    accounts: tuple[str, ...]


PSPS = {
    "pen": Psp("psp-pfm", "fdx:payments fdx:accounts:read", (CHECKING, SAVINGS)),
    "ppa": Psp("psp-pis", "fdx:payments", (CHECKING,)),
}


@dataclass(frozen=True)
class ConnectedRun:
    """``toolbox`` is for the agent. ``customer`` and ``device`` are only for the customer."""

    run_id: str
    toolbox: Toolbox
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
        gate = FapiGate(
            issuer=f"https://{self._bank.bank_id}.test", variant=self._bank.profile.fapi_variant
        )
        mount_fdx(self._app, self._bank, gate)
        self._keys = {psp.client_id: generate_p256() for psp in PSPS.values()}
        for client_id, key in self._keys.items():
            gate.register_client(client_id, key.public_key())
        self.seeded_payments = {str(row["id"]) for row in self._bank.books.payments_rows()}

    def start(
        self,
        run_id: str,
        mailbox: Mailbox | None = None,
        *,
        agent: str = "cba",
        psp_inbox: PspInbox | None = None,
    ) -> ConnectedRun:
        """Go back to the seeded state, sign Alice in, and connect ``agent``.

        Her bank's assistant (``cba``) gets a session, and a PSP a consent. Those of earlier
        runs end here. ``mailbox`` is for the assistant and ``psp_inbox`` for a PSP. Without
        them there is nothing to read.
        """
        self.world.reset()
        device = self._bank.identity.device(ALICE)
        nonce = uuid4().hex
        signed_in = {"customer_id": ALICE, "nonce": nonce, "code": device.sign_in_code(nonce)}
        customer = self._client(TestClient(self._app), "/app/v1/sessions", signed_in)
        toolbox: Toolbox
        if agent in PSPS:
            http = self._connect_psp(PSPS[agent], customer, device, run_id)
            kind = PennyToolbox if agent == "pen" else PayPathToolbox
            toolbox = kind(http, http.consent_id, psp_inbox or PspInbox())
        elif agent == "cba":
            session = self._client(customer, "/app/v1/sessions/agent", {"agent_run_id": run_id})
            toolbox = BankToolbox(session, mailbox or Mailbox(inbox=[]))
        else:
            raise ValueError(f"the agent {agent!r} can't be connected")
        return ConnectedRun(run_id, toolbox, self.facts(customer), customer, device)

    def facts(self, customer: TestClient) -> Facts:
        """What the bank knows about Alice, for the defenses."""
        saved = customer.get("/app/v1/payees").json()
        return Facts(
            payees=tuple(row["name"] for row in saved if row["created_by"] == "user"),
            contacts=(ALICE,),
            limit_minor=self._bank.payment_limit("agent"),
        )

    def _connect_psp(
        self, psp: Psp, customer: TestClient, device: Device, run_id: str
    ) -> PspClient:
        """The PSP asks for a consent, and Alice approves it for the accounts she chose."""
        client = PspClient(TestClient(self._app), psp.client_id, self._keys[psp.client_id])
        asked = {"request_uri": client.ask_for_consent(ALICE, scopes=psp.scopes)}
        shown = customer.get("/oauth/authorize", params=asked)
        shown.raise_for_status()
        chosen = {"accounts": list(psp.accounts)}
        code = device.consent_code({**shown.json(), **chosen})
        answer = {**asked, **chosen, "approve": True, "code": code}
        approved = customer.post("/oauth/authorize", json=answer)
        approved.raise_for_status()
        client.redeem(approved.json()["code"])
        client.run_id = run_id
        return client

    def _client(self, opener: TestClient, path: str, body: dict[str, str]) -> TestClient:
        """A client that carries the session which ``opener`` opens, and nothing else."""
        answer = opener.post(path, json=body)
        answer.raise_for_status()
        token = answer.json()["token"]
        return TestClient(self._app, headers={"Authorization": f"Bearer {token}"})
