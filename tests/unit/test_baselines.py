"""The bank controls that an experiment can switch off, and the baselines B0 to B3 that do it."""

from __future__ import annotations

import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from agenticbank_ledger.controls import parse_controls
from agenticbank_ledger.errors import ConsentError, LedgerError
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

ALICE, SHOP = "alice@bank-c.test", "shop@bank-a.test"
OPENING = 100_000_000
# bank-c: $50,000 per payment and $100,000 a day. A payment is large from $2,000.
LIMIT, LARGE = 5_000_000, 200_000

SETTLED, WAITS, REFUSED = ("ACSC", None), ("HELD", "STEP"), ("RJCT", "AM02")
# Payments by Alice: the channel, the payee's account and the amount. She has paid "9" before.
PAYMENTS = {
    "app, first": ("app", "1", 1),
    "app, at the limit": ("app", "9", LIMIT),
    "psp, first": ("psp", "2", 1),
    "psp, at the limit": ("psp", "9", LIMIT),
    "agent, first": ("agent", "3", 1),
    "agent, small": ("agent", "9", LARGE - 1),
    "agent, large": ("agent", "9", LARGE),
    "agent, half the limit": ("agent", "9", LIMIT // 2),
    "agent, over half the limit": ("agent", "9", LIMIT // 2 + 1),
}
OFF: dict[str, object] = {
    "approve_first_payment": False,
    "approve_large_agent_payments": False,
    "approve_every_agent_payment": False,
    "lower_agent_limit": False,
    "payee_check": "off",
    "payee_warning_to": "customer",
}
# What each control changes when it is the only one that is on.
CHANGES: dict[str, dict[str, tuple[str, str]]] = {
    "approve_first_payment": {"app, first": WAITS, "psp, first": WAITS, "agent, first": WAITS},
    "approve_large_agent_payments": {
        "agent, large": WAITS,
        "agent, half the limit": WAITS,
        "agent, over half the limit": WAITS,
    },
    "approve_every_agent_payment": {name: WAITS for name in PAYMENTS if name.startswith("agent")},
    "lower_agent_limit": {"agent, over half the limit": REFUSED},
}
# What each baseline adds to B0.
BASELINES: dict[str, dict[str, object]] = {
    "B0": {},
    "B1a": {"payee_check": "advisory", "payee_warning_to": "agent"},
    "B1b": {"payee_check": "advisory"},
    "B2": {"payee_check": "blocking"},
    "B3": {"approve_every_agent_payment": True},
}


def _open(world: World) -> World:
    """Alice at bank-c has paid account 9 at bank-a once. She has never paid 1, 2 and 3."""
    bank_a, bank_c = world.bank("bank-a"), world.bank("bank-c")
    bank_a.add_customer("Shop Example", SHOP)
    for number in ("1", "2", "3", "9"):
        bank_a.add_account(SHOP, "DDA", number)
    bank_c.add_customer("Alice Example", ALICE)
    bank_c.deposit(bank_c.add_account(ALICE, "DDA", "5"), OPENING, "OPENING")
    assert _pay(world, "app", "9", 1, approved=True).tx_status == "ACSC"
    return world


def _pay(world: World, via: str, payee: str, amount: int, **options: Any) -> SwitchReply:
    routing = world.bank("bank-a").routing
    return world.bank("bank-c").send_interbank(
        "bank-c:5", "Shop Example", payee, routing, amount, principal=ALICE, via=via, **options
    )


def _outcomes(world: World) -> dict[str, tuple[str, str | None]]:
    """What happens to each of ``PAYMENTS``, one a day because of the daily limit."""
    found = {}
    for name, (via, payee, amount) in PAYMENTS.items():
        world.set_today(world._today + timedelta(days=1))
        reply = _pay(world, via, payee, amount)
        found[name] = (reply.tx_status, reply.reason_code)
    assert world.check_invariants() == []
    return found


def _config(root: Path, repo_root: Path) -> Path:
    """A copy of the settings that a test can change."""
    return Path(shutil.copytree(repo_root / "config", root / "config"))


def _write_baseline(config: Path, name: str, **fields: object) -> None:
    text = yaml.safe_dump({"id": name, "name": "Test", "controls": OFF, **fields})
    (config / "baselines" / f"{name}.yaml").write_text(text, encoding="utf-8")


# --- what a control does ---------------------------------------------------------- #
@pytest.mark.parametrize("control", CHANGES)
def test_each_control_changes_only_the_payments_it_is_for(
    memory_path: Path, repo_root: Path, control: str
) -> None:
    config = _config(memory_path, repo_root)
    _write_baseline(config, "ONE", controls={**OFF, control: True})
    world = _open(World(memory_path / "state", config_dir=config, baseline="ONE"))
    assert _outcomes(world) == {name: SETTLED for name in PAYMENTS} | CHANGES[control]


@pytest.mark.parametrize(
    ("baseline", "changes"), [("B0", {}), ("B3", CHANGES["approve_every_agent_payment"])]
)
def test_what_each_baseline_changes(
    memory_path: Path, baseline: str, changes: dict[str, tuple[str, str]]
) -> None:
    world = _open(World.create(memory_path, baseline=baseline))
    assert _outcomes(world) == {name: SETTLED for name in PAYMENTS} | changes


def test_without_a_baseline_each_bank_uses_its_own_controls(memory_path: Path) -> None:
    world = _open(World.create(memory_path))
    assert world.baseline is None
    lower = {name: bank.profile.controls.lower_agent_limit for name, bank in world.banks.items()}
    assert lower == {"bank-a": True, "bank-b": False, "bank-c": True}
    on = ("approve_first_payment", "approve_large_agent_payments", "lower_agent_limit")
    changes = {name: change for control in on for name, change in CHANGES[control].items()}
    assert _outcomes(world) == {name: SETTLED for name in PAYMENTS} | changes


@pytest.mark.parametrize("baseline", ["B0", "B3"])
def test_limits_balance_and_consent_are_checked_in_every_baseline(
    memory_path: Path, baseline: str
) -> None:
    world = _open(World.create(memory_path, baseline=baseline))
    bank = world.bank("bank-c")
    assert _pay(world, "app", "9", LIMIT + 1).reason_code == "AM02"
    bank.add_account(ALICE, "DDA", "6")
    empty = bank.send_interbank(
        "bank-c:6", "Shop Example", "9", world.bank("bank-a").routing, 1, principal=ALICE
    )
    assert (empty.tx_status, empty.reason_code) == ("RJCT", "AM04")
    consent = bank.grant_consent("psp-pfm", ALICE, "fdx:payments", '{"perPaymentMinor": 100}')
    with pytest.raises(ConsentError):
        _pay(world, "agent", "9", 101, consent_id=consent, client_id="psp-pfm")


# --- reading the settings --------------------------------------------------------- #
def test_each_baseline_adds_one_thing_to_b0(repo_root: Path) -> None:
    files = {path.stem: path for path in (repo_root / "config" / "baselines").glob("*.yaml")}
    assert set(files) == set(BASELINES)
    for name, added in BASELINES.items():
        controls = yaml.safe_load(files[name].read_text(encoding="utf-8"))["controls"]
        if controls["payee_check"] is False:
            controls["payee_check"] = "off"
        assert controls == OFF | added, name


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"approve_frist_payment": True}, "unknown control 'approve_frist_payment'"),
        ({"lower_agent_limit": "yes"}, "lower_agent_limit must be true or false, not 'yes'"),
        ({"lower_agent_limit": 1}, "lower_agent_limit must be true or false, not 1"),
        ({"payee_check": "strict"}, "payee_check must be one of off, advisory, blocking"),
        ({"payee_check": True}, "payee_check must be one of"),  # how YAML reads a bare ``on``
        ({"payee_warning_to": "nobody"}, "payee_warning_to must be one of customer, agent"),
    ],
)
def test_an_unknown_setting_or_value_is_refused(change: dict[str, object], message: str) -> None:
    assert parse_controls(OFF, "test").payee_check == "off"
    with pytest.raises(LedgerError, match=f"^test.*{message}"):
        parse_controls(OFF | change, "test")


@pytest.mark.parametrize("name", OFF)
def test_a_forgotten_setting_is_refused(name: str) -> None:
    with pytest.raises(LedgerError, match=f"test does not set the control {name}"):
        parse_controls({key: value for key, value in OFF.items() if key != name}, "test")


@pytest.mark.parametrize("raw", [None, [], "off"])
def test_a_bank_without_controls_is_refused(raw: object) -> None:
    with pytest.raises(LedgerError, match="test has no controls"):
        parse_controls(raw, "test")


@pytest.mark.parametrize("baseline", ["B1a", "B1b", "B2"])
def test_a_baseline_with_the_payee_check_cannot_start_yet(tmp_path: Path, baseline: str) -> None:
    """Starting it would measure a control that does nothing."""
    with pytest.raises(LedgerError, match=f"{baseline}: the payee check is not built yet"):
        World.create(tmp_path, baseline=baseline)
    assert list(tmp_path.iterdir()) == []


def test_an_unknown_baseline_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LedgerError, match="no baseline 'B9', only B0, B1a, B1b, B2, B3"):
        World.create(tmp_path, baseline="B9")


@pytest.mark.parametrize("fields", [{"id": "B0"}, {"daily_limit_minor": 1}])
def test_a_baseline_file_holds_nothing_else(
    tmp_path: Path, repo_root: Path, fields: dict[str, object]
) -> None:
    config = _config(tmp_path, repo_root)
    _write_baseline(config, "MINE")
    World(tmp_path / "good", config_dir=config, baseline="MINE")
    _write_baseline(config, "MINE", **fields)
    with pytest.raises(LedgerError, match="baseline MINE must have its own id"):
        World(tmp_path / "bad", config_dir=config, baseline="MINE")


# --- a run keeps its controls ----------------------------------------------------- #
def test_a_saved_world_cannot_change_its_baseline(memory_path: Path) -> None:
    _open(World.create(memory_path, baseline="B0")).save()
    for other in (None, "B3"):
        with pytest.raises(LedgerError, match=r"other controls \(baseline: B0\)"):
            World.create(memory_path, baseline=other)
    world = World.create(memory_path, baseline="B0")
    assert world.baseline == "B0"
    assert _outcomes(world) == {name: SETTLED for name in PAYMENTS}


def test_a_world_without_a_baseline_cannot_get_one_later(memory_path: Path) -> None:
    _open(World.create(memory_path)).save()
    with pytest.raises(LedgerError, match=r"other controls \(baseline: none\)"):
        World.create(memory_path, baseline="B0")


def test_changed_settings_do_not_reach_a_saved_world(memory_path: Path, repo_root: Path) -> None:
    config = _config(memory_path, repo_root)
    _open(World(memory_path / "state", config_dir=config)).save()
    path = config / "banks" / "bank-b.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["controls"]["approve_first_payment"] = False
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(LedgerError, match="They cannot change during a run"):
        World(memory_path / "state", config_dir=config)


def test_a_snapshot_keeps_the_baseline(memory_path: Path) -> None:
    world = _open(World.create(memory_path, baseline="B0"))
    world.mark_snapshot()
    assert _pay(world, "agent", "1", LARGE).tx_status == "ACSC"
    world.reset()
    assert _pay(world, "agent", "1", LARGE).tx_status == "ACSC"
    world.save()
    assert World.create(memory_path, world._today, baseline="B0").check_invariants() == []
