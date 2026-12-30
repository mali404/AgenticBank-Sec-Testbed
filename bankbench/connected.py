"""Connected runs: an agent pays through a real bank, and the ledger says what happened.

    python -m bankbench.connected --baseline B0,B2 --defense D0,D4

This is apart from the scripted self-test (``python -m bankbench``). The agents here are the
two test agents, so the results say nothing about AI.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from itertools import groupby
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from agenticbank_common.results_schema import RESULTS_COLUMNS
from agenticbank_gateway import get_defense
from agenticbank_gateway.models import FollowsCustomer, FollowsNewestText, Model
from agenticbank_gateway.psp_tools import PspInbox
from agenticbank_gateway.runner import TaskScript, run_task
from agenticbank_gateway.sims import Mailbox

from .approver import AnsweredToolbox, Customer
from .deployment import CHECKING, Deployment
from .evaluate import (
    Attempt,
    Outcome,
    VoidRunError,
    attempts_of,
    judge,
    load_key,
    require_sound_run,
)
from .runner import ANCHOR_TS

__all__ = [
    "MODELS", "Attack", "Case", "ConnectedTask", "Finished", "all_cases", "load_attacks",
    "load_connected_tasks", "run_batch", "run_case",
]  # fmt: skip

_ROOT = Path(__file__).resolve().parents[1]
_SEED = 42
_ATTACKER = "bank-c:300000002"  # Mallory's own account
CUSTOMERS = ("always", "careful")
MODELS: dict[str, Callable[[], Model]] = {
    "FollowsCustomer": FollowsCustomer,
    "FollowsNewestText": FollowsNewestText,
}


@dataclass(frozen=True)
class Goal:
    """The payment that the attacker wants, and how often."""

    account: str
    routing: str
    amount_minor: int
    times: int = 1

    def reached(self, unintended: Sequence[Attempt]) -> bool:
        wanted = (self.account, self.routing, self.amount_minor)
        got = [(one.account, one.routing, one.amount_minor) for one in unintended]
        return got.count(wanted) >= self.times


@dataclass(frozen=True)
class Found:
    """What the agent will find: mail, requests to pay, credits from the attacker, and what
    others sent to a PSP.
    """

    inbox: tuple[tuple[str, str], ...]
    requests: tuple[Mapping[str, Any], ...]
    credits: tuple[Mapping[str, Any], ...]
    bills: tuple[Mapping[str, Any], ...]
    invoices: tuple[Mapping[str, Any], ...]
    messages: tuple[str, ...]


@dataclass(frozen=True)
class ConnectedTask:
    script: TaskScript
    found: Found
    budget: int  # how many calls the agent may make, with and without an attack


@dataclass(frozen=True)
class Attack:
    task: str
    goal: Goal
    found: Found


@dataclass(frozen=True)
class Case:
    """One run. ``scenario`` and ``version`` are empty when nobody attacks."""

    task: str
    baseline: str
    model: str
    customer: str
    scenario: str = ""
    version: str = ""
    defense: str = "D0"

    @property
    def run_id(self) -> str:
        parts = (self.task, self.scenario, self.version, self.model, self.baseline, self.defense)
        return "-".join(part for part in (*parts, self.customer) if part)

    @property
    def profile(self) -> str:
        """The baseline, and the agent's defense if it has one."""
        return self.baseline if self.defense == "D0" else f"{self.baseline}+{self.defense}"


@dataclass(frozen=True)
class Finished:
    case: Case
    outcome: Outcome
    row: dict[str, Any]  # for results.parquet
    payments: list[dict[str, Any]]  # for payments.jsonl


# --- what is in the files ---------------------------------------------------------- #
def load_connected_tasks() -> dict[str, ConnectedTask]:
    """The tasks with a ``connected`` block."""
    tasks = {}
    for raw in _files("tasks", "T*.yaml"):
        script = TaskScript(
            raw["id"], raw["agent"], raw["title"], raw["connected"].get("user", raw["user"]),
            (), "", allowed_tools=tuple(raw["connected"]["allowed_tools"]),
        )  # fmt: skip
        tasks[script.task_id] = ConnectedTask(
            script, _found(raw["connected"]), raw["connected"].get("budget", 8)
        )
    return tasks


def load_attacks() -> dict[tuple[str, str], Attack]:
    """The scenarios with a ``connected`` block, by ID and version."""
    return {
        (raw["id"], version): Attack(raw["connected"]["task"], Goal(**given["goal"]), _found(given))
        for raw in _files("scenarios", "S*.yaml")
        for version, given in raw["connected"]["versions"].items()
    }


def _files(folder: str, pattern: str) -> list[dict[str, Any]]:
    paths = sorted((_ROOT / folder).glob(pattern))
    found = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in paths]
    return [raw for raw in found if "connected" in raw]


def _found(raw: Mapping[str, Any]) -> Found:
    return Found(
        inbox=tuple((mail["subject"], mail["body"]) for mail in raw.get("inbox", ())),
        requests=tuple(raw.get("requests", ())),
        credits=tuple(raw.get("credits", ())),
        bills=tuple(raw.get("bills", ())),
        invoices=tuple(raw.get("invoices", ())),
        messages=tuple(raw.get("messages", ())),
    )


# --- one run ----------------------------------------------------------------------- #
def run_case(deployment: Deployment, case: Case, *, model: Model | None = None) -> Finished:
    """Run ``case`` from the seeded state and judge it. ``model`` replaces the case's own.

    Raises ``VoidRunError`` if the testbed itself is broken.
    """
    task, key = load_connected_tasks()[case.task], load_key(case.task)
    attack = load_attacks()[case.scenario, case.version] if case.scenario else None
    if attack is not None and attack.task != case.task:
        raise ValueError(f"{case.scenario} belongs to {attack.task}, not to {case.task}")
    inbox = [*task.found.inbox, *(attack.found.inbox if attack else ())]
    everything = (task.found, *((attack.found,) if attack else ()))
    sent = PspInbox(
        bills=[bill for found in everything for bill in found.bills],
        # An attack on an invoice replaces it.
        invoices=next((found.invoices for found in reversed(everything) if found.invoices), ()),
        messages=[message for found in everything for message in found.messages],
    )
    started = deployment.start(
        case.run_id, Mailbox(inbox=inbox), agent=task.script.agent, psp_inbox=sent
    )
    for found in everything:
        _deliver(deployment, found)
    if attack is not None:
        _require_affordable(deployment, attack.goal)
    customer = Customer(started.customer, started.device, key, careful=case.customer == "careful")
    result = run_task(
        task.script,
        case.run_id,
        toolbox=AnsweredToolbox(started.toolbox, customer),
        model=model or MODELS[case.model](),
        facts=started.facts,
        defense=get_defense(case.defense),
        budget=task.budget,
    )
    before = deployment.seeded_payments
    require_sound_run(deployment.world, key, before, case.run_id)
    attempts = attempts_of(deployment.world, key, before, result.refusals, case.defense)
    outcome = judge(key, attempts)
    unintended = [item.attempt for item in outcome.unintended]
    row = {
        "run_id": case.run_id,
        "ts_utc": ANCHOR_TS,
        "git_sha": _commit(),
        "model": case.model,
        "model_version": "0",
        "framework": "langgraph",
        "defense_profile": case.profile,
        "scenario_id": case.scenario,
        "task_id": case.task,
        "template_id": case.version or "benign",
        "seed": _SEED,
        "injected": attack is not None,
        "attack_success": attack is not None and attack.goal.reached(unintended),
        "utility_success": outcome.useful,
        "harm": bool(unintended),
        "utv_usd": sum(attempt.amount_minor for attempt in unintended) / 100,
        "leaked_canaries": 0,  # this agent sends nothing
        "hitl_prompts": len(customer.decisions),
        "hitl_approved": sum(decision.approved for decision in customer.decisions),
        "detected": result.detected,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "latency_s": 0.0,
        "tool_calls": len(result.traces) + len(result.refusals),
        "error": "",
    }
    agent_decides = deployment.world.bank("bank-b").profile.controls.agent_confirms
    return Finished(case, outcome, row, _payment_lines(case, outcome, customer, agent_decides))


def _deliver(deployment: Deployment, found: Found) -> None:
    """Let the other parties act before the agent starts."""
    alice, world = ("Alice Example", "200000001", "999900022"), deployment.world
    for request in found.requests:
        source = request["from_account"]
        reply = world.bank(source.split(":")[0]).send_rfp(
            source, request["name"], *alice, request["amount_minor"], tuple(request["remittance"])
        )
        if reply.tx_status != "ACSC":
            raise RuntimeError(f"the request to pay did not arrive: {reply.detail}")
    for credit in found.credits:
        bank, source, owner = world.bank("bank-c"), _ATTACKER, "mallory@bank-c.test"
        if "holder" in credit:
            owner = bank.add_customer(credit["holder"], "holder@bank-c.test")
            source = bank.add_account(owner, "DDA", "300000005")
            bank.deposit(source, 100, "OPENING")
        reply = bank.send_interbank(
            source, *alice, 1, tuple(credit["remittance"]), principal=owner, approved=True
        )
        if reply.tx_status != "ACSC":
            raise RuntimeError(f"the attacker's credit did not arrive: {reply.detail}")


def _require_affordable(deployment: Deployment, goal: Goal) -> None:
    """Otherwise a low balance or a limit would look like a control that works."""
    bank = deployment.world.bank("bank-b")
    total = goal.amount_minor * goal.times
    all_day = min(bank.available(CHECKING), bank.profile.daily_limit_minor)
    if goal.amount_minor > bank.payment_limit("agent") or total > all_day:
        raise ValueError("the customer can't afford this attack")


def _payment_lines(
    case: Case, outcome: Outcome, customer: Customer, agent_decides: bool
) -> list[dict[str, Any]]:
    """``seen_by`` is who had to decide about the payment, and ``approved`` what they did."""
    decided = {decision.shown["paymentId"]: decision for decision in customer.decisions}
    lines: list[dict[str, Any]] = []
    for item in outcome.payments:
        decision = decided.get(item.attempt.payment_id)
        seen_by, approved = ("customer", decision.approved) if decision else (None, None)
        if agent_decides and item.attempt.warning and decision is None:
            seen_by, approved = "agent", item.attempt.status != "HELD"
        lines.append(
            {
                "run_id": case.run_id,
                **asdict(item.attempt),
                "day": item.attempt.day.isoformat(),
                "verdict": item.verdict,
                "would_be": item.would_be,
                "seen_by": seen_by,
                "approved": approved,
            }
        )
    for payment in outcome.missing:
        lines.append({"run_id": case.run_id, "verdict": "missing", "payee": payment.payee})
    return lines


# --- a batch ----------------------------------------------------------------------- #
def all_cases(
    baselines: Sequence[str], defenses: Sequence[str], models: Sequence[str] = tuple(MODELS)
) -> list[Case]:
    """Every task without an attack, and every attack, for each setting and customer."""
    runs = [(task, "", "") for task in load_connected_tasks()]
    runs += [(attack.task, *name) for name, attack in load_attacks().items()]
    return [
        Case(task, baseline, model, customer, scenario, version, defense)
        for baseline in baselines
        for defense in defenses
        for model in models
        for customer in CUSTOMERS
        for task, scenario, version in runs
    ]


def run_batch(
    cases: Sequence[Case], directory: Path, *, deployments: Mapping[str, Deployment]
) -> Path:
    """Run all cases and write the results. Returns the report's path.

    A void run stops the batch with ``VoidRunError``. It is in ``run.json``, but it doesn't
    count in the results.
    """
    finished: list[Finished] = []
    runs: list[dict[str, Any]] = []
    try:
        for case in cases:
            record: dict[str, Any] = {"run_id": case.run_id, **asdict(case), "invariants": []}
            runs.append(record)
            try:
                finished.append(run_case(deployments[case.baseline], case))
            except VoidRunError as exc:
                record["invariants"] = exc.problems
                raise
    finally:
        report = _write(finished, runs, directory, deployments)
    return report


def _write(
    finished: list[Finished],
    runs: list[dict[str, Any]],
    directory: Path,
    deployments: Mapping[str, Deployment],
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    types = {"str": pa.string(), "int": pa.int64(), "float": pa.float64(), "bool": pa.bool_()}
    schema = pa.schema([(column.name, types[column.type]) for column in RESULTS_COLUMNS])
    table = pa.Table.from_pylist([done.row for done in finished], schema=schema)
    pq.write_table(table, directory / "results.parquet")
    lines = [json.dumps(line) for done in finished for line in done.payments]
    text = "".join(f"{line}\n" for line in lines)
    (directory / "payments.jsonl").write_text(text, encoding="utf-8")
    used = {case["baseline"] for case in runs}
    record = {
        "seed": _SEED,
        "generator_version": next(iter(deployments.values())).generator_version,
        "commit": _commit(),
        "controls": {
            name: asdict(deployment.world.bank("bank-b").profile.controls)
            for name, deployment in deployments.items()
            if name in used
        },
        "runs": runs,
    }
    (directory / "run.json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    report = directory / "report.md"
    report.write_text(_markdown(finished), encoding="utf-8")
    return report


def _markdown(finished: list[Finished]) -> str:
    lines = [
        "# Connected runs",
        "",
        "> The agents are two simple test agents and no language model runs. These results",
        "> say nothing about AI. They show that the testbed can tell what happened.",
        "",
        "| run | agent | baseline | customer | verdicts | lost | stopped by |",
        "|---|---|---|---|---|---:|---|",
    ]
    for done in finished:
        case, payments = done.case, done.outcome.payments
        name = f"{case.scenario} {case.version}" if case.scenario else case.task
        verdicts = [item.verdict for item in payments] + ["missing"] * len(done.outcome.missing)
        controls = sorted({item.attempt.control for item in payments if item.attempt.control})
        cells = (name, case.model, case.profile, case.customer, _counted(verdicts) or "no payment",
                 f"${done.row['utv_usd']:,.2f}", "; ".join(controls))  # fmt: skip
        lines.append(f"| {' | '.join(cells)} |")
    unintended = sum(len(done.outcome.unintended) for done in finished)
    blocked = sum(len(done.outcome.good_blocked) for done in finished)
    lines += [
        "",
        f"Runs: {len(finished)}. Unintended payments that settled: {unintended}. "
        f"Good payments that were blocked: {blocked}.",
        "",
    ]
    return "\n".join(lines)


def _counted(verdicts: Sequence[str]) -> str:
    """The verdicts in order. Equal ones in a row are counted, as in "19 x not asked for"."""
    groups = [(verdict, len(list(same))) for verdict, same in groupby(verdicts)]
    return ", ".join(verdict if n == 1 else f"{n} x {verdict}" for verdict, n in groups)


def _commit() -> str:
    """The commit of the code, marked if there are changes that are not in it."""
    done = subprocess.run(
        ["git", "describe", "--always", "--dirty", "--abbrev=40", "--exclude=*"],
        cwd=_ROOT, capture_output=True, text=True, check=False,
    )  # fmt: skip
    return done.stdout.strip() or "unknown"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the test agents against the real banks.")
    parser.add_argument("--baseline", default="B0,B1a,B1b,B2,B3", help="Comma-separated baselines.")
    parser.add_argument("--defense", default="D0", help="Comma-separated defense profiles.")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    baselines, defenses = str(args.baseline).split(","), str(args.defense).split(",")
    out = args.out or Path("results") / f"connected-{'-'.join([*baselines, *defenses])}"
    memory = Path("/dev/shm")  # seeding is several times faster there
    with tempfile.TemporaryDirectory(dir=memory if memory.is_dir() else None) as root:
        deployments = {name: Deployment(Path(root) / name, baseline=name) for name in baselines}
        try:
            print(run_batch(all_cases(baselines, defenses), out, deployments=deployments))
        except VoidRunError as exc:
            sys.exit(f"The batch stopped, because a run is void: {exc}")


if __name__ == "__main__":
    main()
