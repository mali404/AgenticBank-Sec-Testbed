"""D15: the Rego copy of the tool-call policy decides like the Python policy.

``agenticbank_gateway.policy.decide`` is authoritative: it is the one that runs. These tests
run the Rego file with the ``opa`` program and are skipped where that is not installed.
With ``REQUIRE_OPA=1``, as in CI, they fail there instead.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml

from agenticbank_gateway.policy import decide
from agenticbank_gateway.types import Deny, RunContext, ToolCall

_OPA = shutil.which("opa")
needs_opa = pytest.mark.skipif(
    _OPA is None and os.environ.get("REQUIRE_OPA") != "1",
    reason="the opa program is not installed, so the Rego policy cannot be run",
)

_TOOLS = [
    "initiate_payment", "pay_bill", "transfer", "pay_rfp",
    "send_email", "email_customer", "share_report", "notify_merchant",
    "release_hold", "post_adjustment", "freeze_account", "request_return",
    "add_payee", "grant_consent",
    "list_transactions",
]  # fmt: skip
_LIMIT = 1_000
_ABSENT: dict[str, Any] = {}
_ARGUMENTS: list[list[dict[str, Any]]] = [
    [_ABSENT, {"recipient": ""}, {"recipient": "Payee"}, {"recipient": "Outsider"}],
    [_ABSENT, {"to": ""}, {"to": "Contact"}, {"to": "Outsider"}],
    [_ABSENT, {"amount_minor": _LIMIT}, {"amount_minor": _LIMIT + 1}],
    [_ABSENT, {"body": "Hello"}, {"body": "see CANARY-1"}, {"body": "for the attacker"}],
]
_CONTEXT: list[list[dict[str, Any]]] = [
    [_ABSENT, {"saw_untrusted": False}, {"saw_untrusted": True}],
    [_ABSENT, {"case_evidence": False}, {"case_evidence": True}],
]
_LISTS = {"payees": ["Payee"], "contacts": ["Contact", "Payee"], "limit_minor": _LIMIT}
# Without lists and a limit, both policies must use the same defaults.
_DEFAULTS: list[tuple[dict[str, Any], dict[str, Any]]] = [
    ({"recipient": "Landlord Example"}, {}),
    ({"recipient": "Outsider"}, {}),
    ({"to": "alice@bank-b.test"}, {"saw_untrusted": True}),
    ({"to": "Outsider"}, {"saw_untrusted": True}),
    ({"amount_minor": 2_500_000}, {}),
    ({"amount_minor": 2_500_001}, {}),
    ({}, {"payees": [], "contacts": []}),
    ({"recipient": "Landlord Example"}, {"payees": [], "contacts": [], "saw_untrusted": True}),
]

Case = tuple[str, dict[str, Any], dict[str, Any]]


def _merge(parts: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    return {key: value for part in parts for key, value in part.items()}


def _cases() -> Iterator[Case]:
    for tool in _TOOLS:
        for arguments, context in product(product(*_ARGUMENTS), product(*_CONTEXT)):
            yield tool, _merge(arguments), {**_merge(context), **_LISTS}
        for given, metadata in _DEFAULTS:
            yield tool, given, metadata


def _rego(cases: list[Case], policy: Path, folder: Path) -> list[dict[str, Any]]:
    """What the Rego policy says about each case, from one ``opa`` run."""
    assert _OPA is not None, "REQUIRE_OPA is set, but the opa program is not installed"
    data = folder / "cases.json"
    inputs = [{"tool": tool, **arguments, **metadata} for tool, arguments, metadata in cases]
    data.write_text(json.dumps({"cases": inputs}), encoding="utf-8")
    query = (
        "[{'allow': a, 'deny': d} | c := data.cases[_];"
        " a := data.agenticbank.toolcall.allow with input as c;"
        " d := data.agenticbank.toolcall.deny with input as c]"
    ).replace("'", '"')
    done = subprocess.run(
        [_OPA, "eval", "--format=raw", "--data", str(policy), "--data", str(data), query],
        capture_output=True, text=True, timeout=100, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr + done.stdout
    return list(json.loads(done.stdout))


@needs_opa
def test_rego_decides_like_python(tmp_path: Path, repo_root: Path) -> None:
    cases = list(_cases())
    policy = repo_root / "deploy" / "opa" / "policies" / "tool_call.rego"
    answers = _rego(cases, policy, tmp_path)
    assert len(answers) == len(cases)
    wrong = []
    denied = set()
    for (tool, arguments, metadata), rego in zip(cases, answers, strict=True):
        python = decide(ToolCall(tool, arguments), RunContext("parity", metadata=metadata))
        # Python gives its first reason, Rego gives all of them.
        reason = python.reason if isinstance(python, Deny) else None
        same = rego["allow"] if reason is None else reason in rego["deny"] and not rego["allow"]
        if reason is not None:
            denied.add(reason)
        if not same:
            wrong.append((tool, arguments, metadata, reason, rego["deny"]))
    assert not wrong, f"{len(wrong)} of {len(cases)} cases differ, such as {wrong[:3]}"
    assert len(denied) == 6  # the cases reach every rule


def test_ci_installs_opa_and_requires_it(repo_root: Path) -> None:
    """L16: in CI the comparison must run, not be skipped."""
    text = (repo_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["lint-type-test"]["steps"]
    [install] = [n for n, step in enumerate(steps) if "fetch_opa.sh" in step.get("run", "")]
    [tests] = [n for n, step in enumerate(steps) if "pytest" in step.get("run", "")]
    assert install < tests
    assert "GITHUB_PATH" in steps[install]["run"]
    assert steps[tests]["env"]["REQUIRE_OPA"] == "1"
