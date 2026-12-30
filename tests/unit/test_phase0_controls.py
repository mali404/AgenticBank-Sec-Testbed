"""L05: the control mapping claims only what its evidence shows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from agenticbank_fdx.fapi import FapiGate
from agenticbank_gateway import runner
from agenticbank_gateway.types import RunContext
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.identity import Identity, Session
from agenticbank_ledger.simnow import SwitchReply
from controls import evidence


def _controls(repo_root: Path) -> list[dict[str, Any]]:
    raw = yaml.safe_load((repo_root / "controls" / "controls.yaml").read_text(encoding="utf-8"))
    controls: list[dict[str, Any]] = raw["controls"]
    return controls


def test_every_control_says_what_its_evidence_is(repo_root: Path) -> None:
    controls = _controls(repo_root)
    assert len(controls) == 55
    for control in controls:
        assert control.get("evidence") in ("code", "file", "none"), control["id"]
        missing = str(control["implementation"]).startswith("Not implemented. ")
        assert missing == (control["evidence"] == "none"), control["id"]


def test_readme_counts_match(repo_root: Path) -> None:
    counts = Counter(control.get("evidence") for control in _controls(repo_root))
    text = (repo_root / "controls" / "README.md").read_text(encoding="utf-8")
    for level in ("code", "file", "none"):
        assert f"| `{level}` | {counts[level]} |" in text


def _nothing(*_: object, **__: object) -> None:
    return None


def _rejected(*_: object, **__: object) -> SwitchReply:
    return SwitchReply("RJCT", "CUST", b"", 0.0)


def _any_budget(**fields: Any) -> RunContext:
    return RunContext(**{**fields, "tool_call_budget": 99})


# A check that runs a feature must fail when the feature is broken.
_BROKEN: list[tuple[str, object, str, Callable[..., object]]] = [
    ("AC-3", evidence, "check_consent", _nothing),
    ("AC-21", evidence, "check_consent", _nothing),
    ("AC-3", Bank, "require_consent", _nothing),
    ("AC-21", Bank, "require_consent", _nothing),
    ("AU-8", Bank, "_ts", lambda _: "2026-01-01T00:00:00"),
    ("IA-3", FapiGate, "check_resource", _nothing),
    ("IA-8", Identity, "session", lambda *_: Session("S", "alice", "app", None, "")),
    ("IA-11", Identity, "require_approval_code", _nothing),
    ("IA-11", Identity, "require_consent_code", _nothing),
    ("IR-4", Bank, "freeze_account", _nothing),
    ("IR-4", Bank, "request_return", _rejected),
    ("IR-4", Bank, "revoke_consent", _nothing),
    ("SC-5", runner, "RunContext", _any_budget),
    ("SC-13", evidence, "verify_instruction", _nothing),
    ("SI-10", evidence, "validate_xsd", lambda xml, *_: SimpleNamespace(ok=b"<not" not in xml)),
]


@pytest.mark.parametrize(("control_id", "target", "name", "broken"), _BROKEN)
def test_check_fails_when_the_feature_is_broken(
    monkeypatch: pytest.MonkeyPatch,
    control_id: str,
    target: object,
    name: str,
    broken: Callable[..., object],
) -> None:
    evidence.check(control_id)
    monkeypatch.setattr(target, name, broken)
    with pytest.raises(Exception):  # noqa: B017 - any failure shows that it ran
        evidence.check(control_id)
