"""Shared fixtures and Hypothesis profiles.

Two Hypothesis profiles are registered:

* ``ci`` (default) — 1,000 examples, no deadline, fixed seed so CI is
  deterministic. This is the ISO M1 acceptance profile and the one ``make test``
  uses.
* ``dev`` — 100 examples for a faster local loop.

Select a profile with ``HYPOTHESIS_PROFILE=dev`` (defaults to ``ci``).
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, Phase, settings

from agenticbank_ledger import world as ledger_world
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.identity import Session
from agenticbank_ledger.simnow import SwitchReply

REPO_ROOT = Path(__file__).resolve().parents[1]

CI_MAX_EXAMPLES = 1000

# Tests that make many small databases spend most of their time waiting for a disk.
MEMORY_DIR = Path("/dev/shm") if Path("/dev/shm").is_dir() else None

settings.register_profile(
    "ci",
    max_examples=CI_MAX_EXAMPLES,
    deadline=None,
    derandomize=True,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
    phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.target),
)
settings.register_profile(
    "dev",
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


# --- playing a customer ----------------------------------------------------------- #
def sign_in(bank: Bank, customer: str) -> tuple[Session, str]:
    """The session and token of a customer who has just signed in with their device."""
    nonce = uuid4().hex
    return bank.identity.sign_in(
        customer, nonce, bank.identity.device(customer).sign_in_code(nonce)
    )


def label(bank: Bank, customer: str, via: str) -> dict[str, Any]:
    """What the app stores with a payment: the channel, run ID and ID of a new session."""
    session, _ = sign_in(bank, customer)
    if via == "agent":
        session, _ = bank.identity.open_agent_session(session, "run-1")
    return {"via": via, "agent_run_id": session.agent_run_id, "session_id": session.id}


def signed_in(bank: Bank, customer: str) -> dict[str, str]:
    """The request header of a customer who has just signed in."""
    return {"Authorization": f"Bearer {sign_in(bank, customer)[1]}"}


def agent_of(bank: Bank, customer: str, run_id: str = "run-1") -> dict[str, str]:
    """The request header of an agent for which the customer has opened a session."""
    _, token = bank.identity.open_agent_session(sign_in(bank, customer)[0], run_id)
    return {"Authorization": f"Bearer {token}"}


def approval_code(bank: Bank, approval_id: str, customer: str) -> str:
    """What the customer's device shows for a request. Empty if they have no such one."""
    for shown in bank.pending_approvals(customer):
        if shown["approvalId"] == approval_id:
            return bank.identity.device(customer).approval_code(shown)
    return ""


def approve(bank: Bank, approval_id: str, customer: str) -> SwitchReply:
    """The customer approves a payment with their device."""
    return bank.approve_hitl(approval_id, customer, approval_code(bank, approval_id, customer))


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def memory_path() -> Iterator[Path]:
    """Like ``tmp_path``, but in memory where the system has that."""
    with tempfile.TemporaryDirectory(dir=MEMORY_DIR) as root:
        yield Path(root)


@pytest.fixture
def known_payees(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat every payee as paid before, for tests that are not about new payees.

    The real rule is tested in ``test_phase0_new_payee.py``.
    """
    monkeypatch.setattr(Bank, "_is_new_payee", lambda self, order: False)


@pytest.fixture
def agents_pay_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switch off the approval of every agent payment, for tests about something else.

    The banks' own settings have it on. ``test_agent_approval.py`` tests that. A world with a
    baseline is not affected.
    """
    load = ledger_world._load_profiles

    def without(path: Path) -> list[Any]:
        return [
            replace(one, controls=replace(one.controls, approve_every_agent_payment=False))
            for one in load(path)
        ]

    monkeypatch.setattr(ledger_world, "_load_profiles", without)
