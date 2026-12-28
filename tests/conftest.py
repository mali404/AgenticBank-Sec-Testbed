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
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Phase, settings

from agenticbank_ledger.bank import Bank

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
