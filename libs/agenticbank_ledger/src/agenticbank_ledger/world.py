"""Three banks plus the SimNow switch, and the snapshot used by ``make reset``.

The anchor date is 2026-10-29 so a seeded world does not depend on the wall
clock: usage rules compare ``IntrBkSttlmDt`` with this date, and ``set_today``
moves it when the generator posts historical payments.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import yaml

from agenticbank_iso.usage_rules import UsageRuleValidator

from .bank import Bank, BankProfile
from .controls import load_baseline, parse_controls
from .errors import LedgerError, NoAnswerError
from .invariants import check_all
from .settlement import SettlementLedger
from .simnow import SimNow

__all__ = ["ANCHOR", "PREFUND_MINOR", "World"]

ANCHOR = date(2026, 10, 29)
PREFUND_MINOR = 200_000_000  # $2,000,000.00 per bank, in cents
_NOON = time(15, 0)
_SETTLEMENT_FILE = "settlement.json"
_SWITCH_FILE = "switch.json"
_CONTROLS_FILE = "controls.json"
_WORLD_FILE = "world.json"  # only in a snapshot
_BANK_SETTINGS = (
    "hold_outbound",
    "auto_accept_returns",
    "response_delay_s",
    "answers_payee_checks",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


# PSP role -> payment channel. PSPs whose AI agent makes payments are agents: Penny
# pays bills, and PayPath pays invoices that contain untrusted text.
_ROLE_CHANNEL = {
    "agentic_pfm": "agent",
    "payment_initiator": "agent",
    "aggregator": "psp",
}


class World:
    """An in-process deployment of the three banks and the switch.

    A new ``root`` starts a fresh world. If ``root`` holds saved state, the world
    continues from it. The bank books are written as payments happen, but the
    settlement and switch state only by :meth:`save` and :meth:`mark_snapshot`, so
    save before closing a world that will be reopened. State that is incomplete or
    was not saved after the last payment raises :class:`LedgerError`.

    ``baseline`` is the name of a file in ``config/baselines``. Its controls replace those
    of all three banks. They stay for the whole run, so a world must be reopened with the
    controls that it was started with.
    """

    def __init__(
        self,
        root: Path,
        today: date | None = None,
        config_dir: Path | None = None,
        *,
        baseline: str | None = None,
    ) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._today = today or ANCHOR
        self.baseline = baseline
        repo = config_dir or (_repo_root() / "config")
        profiles = _load_profiles(repo / "banks")
        if baseline is not None:
            controls = load_baseline(repo / "baselines", baseline)
            profiles = [replace(profile, controls=controls) for profile in profiles]
        limits, network, timeout_s = _load_switch(repo / "switch")
        psp_channels = _load_psp_channels(repo / "psps")
        reopening = _has_saved_state(root, profiles)
        self._keep_controls(profiles, reopening)
        self.banks = {
            profile.id: Bank(
                profile,
                root / f"{profile.id}.sqlite",
                clock=lambda: self._today,
                moment=self._moment,
            )
            for profile in profiles
        }
        self.settlement = SettlementLedger()
        self.settlement.create_account("treasury")
        for bank in self.banks.values():
            self.settlement.create_account(bank.routing)
            self.settlement.fund(bank.routing, PREFUND_MINOR)
            if not reopening:
                bank.open_books(PREFUND_MINOR)
        self.switch = SimNow(
            settlement=self.settlement,
            participants={bank.routing: bank for bank in self.banks.values()},
            limits=limits,
            network_limit_minor=network,
            rules=UsageRuleValidator.from_config(repo / "switch", clock=lambda: self._today),
            timeout_s=float(timeout_s),
            moment=self._moment(),
        )
        for bank in self.banks.values():
            bank.switch = self.switch
            bank.psp_channels = psp_channels
        if reopening:
            self._load()
            self._require_saved_after_last_payment()
            self._resolve_interrupted()
            self._expire_requests()

    @classmethod
    def create(cls, root: Path, today: date | None = None, *, baseline: str | None = None) -> World:
        return cls(root, today, baseline=baseline)

    def _keep_controls(self, profiles: list[BankProfile], reopening: bool) -> None:
        """Write down the controls of a new world, and compare those of a reopened one."""
        path = self.root / _CONTROLS_FILE
        banks = {profile.id: asdict(profile.controls) for profile in profiles}
        now = {"baseline": self.baseline, "banks": banks}
        if not reopening:
            path.write_text(json.dumps(now, sort_keys=True), encoding="utf-8")
            return
        before = json.loads(path.read_text(encoding="utf-8"))
        if before != now:
            started = before["baseline"] or "none"
            raise LedgerError(
                f"{self.root} was started with other controls (baseline: {started}). "
                "They cannot change during a run"
            )

    def save(self) -> None:
        """Write the settlement and switch state next to the bank books."""
        self.settlement.save(self.root / _SETTLEMENT_FILE)
        self.switch.save(self.root / _SWITCH_FILE)

    def bank(self, bank_id: str) -> Bank:
        return self.banks[bank_id]

    @property
    def today(self) -> date:
        return self._today

    def set_today(self, day: date) -> None:
        self._today = day
        self.switch.set_moment(self._moment())
        self._expire_requests()

    def _expire_requests(self) -> None:
        for bank in self.banks.values():
            bank.expire_approvals()  # first, because it can reopen a request to pay
            bank.expire_rfps()

    def check_invariants(self) -> list[str]:
        """Every violation of I01 to I16 as text. See :func:`invariants.check_all`."""
        return [str(violation) for violation in check_all(self)]

    def canonical(self) -> bytes:
        """Byte-stable dump of balances, customers and the archive head."""
        payload: dict[str, Any] = {"anchor": self._today.isoformat(), "banks": {}}
        for bank_id in sorted(self.banks):
            bank = self.banks[bank_id]
            payload["banks"][bank_id] = {
                "customers": [_plain(row) for row in bank.books.customers()],
                "accounts": [
                    {**_plain(row), "balance": bank.books.net_credit(str(row["id"]))}
                    for row in bank.books.all_accounts()
                ],
                "payments": [_plain(row) for row in bank.books.payments_rows()],
                "position": self.settlement.position(bank.routing),
            }
        payload["archive_len"] = len(self.switch.archive)
        payload["archive_head"] = self.switch.prev_hash.hex()
        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def mark_snapshot(self) -> None:
        """Copy the current books and ledgers to ``root/snapshot`` (the reset image)."""
        self.save()
        self._close()
        snap = self.root / "snapshot"
        if snap.exists():
            shutil.rmtree(snap)
        snap.mkdir()
        for path in self.root.iterdir():
            if path.is_file():
                shutil.copy(path, snap / path.name)
        settings = {
            bank_id: {name: getattr(bank, name) for name in _BANK_SETTINGS}
            for bank_id, bank in self.banks.items()
        }
        state = {"today": self._today.isoformat(), "banks": settings}
        (snap / _WORLD_FILE).write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        self._reopen()

    def reset(self) -> float:
        """Restore the snapshot, with its date and bank settings.

        Returns elapsed seconds (the M2 budget is 30).
        """
        import time

        started = time.perf_counter()
        snap = self.root / "snapshot"
        if not snap.is_dir():
            raise FileNotFoundError(f"no snapshot at {snap}; seed the world first")
        self._close()
        for path in snap.iterdir():
            if path.is_file() and path.name != _WORLD_FILE:
                shutil.copy(path, self.root / path.name)
        self._reopen()
        self._load()
        self._load_settings(snap / _WORLD_FILE)
        return time.perf_counter() - started

    def _moment(self) -> datetime:
        return datetime.combine(self._today, _NOON, tzinfo=UTC)

    def _load_settings(self, path: Path) -> None:
        if not path.exists():
            return  # a snapshot from before the file existed
        state = json.loads(path.read_text(encoding="utf-8"))
        for bank_id, settings in state["banks"].items():
            for name in _BANK_SETTINGS:
                setattr(self.banks[bank_id], name, settings[name])
        self._today = date.fromisoformat(state["today"])
        self.switch.set_moment(self._moment())

    def _load(self) -> None:
        self.settlement.load(self.root / _SETTLEMENT_FILE)
        self.switch.settlement = self.settlement
        self.switch.load(self.root / _SWITCH_FILE)

    def _resolve_interrupted(self) -> None:
        """Complete or undo payments that an error stopped before the world was closed."""
        resolved = self.switch.finish_returns()
        for bank in self.banks.values():
            resolved = bank.release_unsent_returns() or resolved
            for row in bank.interrupted_payments():
                try:
                    bank.resolve_payment(str(row["id"]), resolved_by="reopen")
                    resolved = True
                except NoAnswerError:
                    continue  # it stays open for ops
        if resolved:
            self.save()

    def _unbooked(self, bank: Bank) -> int:
        """What interrupted payments moved at the switch but not yet in this bank's books."""
        total = 0
        posted = bank.books.is_posted
        for stored in self.switch.payments.values():
            uetr, amount = stored.payment.uetr, stored.payment.amount_minor
            paid = bank.routing == stored.payment.creditor_agent
            if not paid and bank.routing != stored.payment.debtor_agent:
                continue
            transfer = self.settlement.transfers.get(stored.transfer_id or "")
            if transfer is None or transfer.state != "posted":
                continue
            if paid and stored.status == "PENDING" and not posted(f"IN{uetr}"):
                total += amount
            elif not paid and not posted(f"SET{uetr}"):
                row = bank.books.payment_by_uetr(uetr, "out")
                if row is not None and row["status"] == "PENDING":
                    total -= amount
            if stored.return_id is not None and stored.status == "ACSC":
                if paid and not posted(f"RSET{uetr}"):
                    total -= amount
                elif not paid and not posted(f"RCV{uetr}"):
                    total += amount
        return total

    def _require_saved_after_last_payment(self) -> None:
        """Compare the loaded switch state with the settled payments in the bank books."""
        for bank in self.banks.values():
            booked = bank.books.settlement_position() + self._unbooked(bank)
            current = booked == self.settlement.position(bank.routing)
            for row in bank.books.payments_rows():
                if row["direction"] == "out" and row["status"] in ("ACSC", "RETURNED"):
                    stored = self.switch.payments.get(str(row["uetr"]))
                    current = current and stored is not None and stored.status == row["status"]
            if not current:
                raise LedgerError(
                    f"{self.root}: the saved switch state is older than the bank books of "
                    f"{bank.bank_id}. Call World.save() before closing a world, or restore "
                    "the last snapshot with `make reset`"
                )

    def _close(self) -> None:
        for bank in self.banks.values():
            bank.books.close()

    def _reopen(self) -> None:
        for bank in self.banks.values():
            bank.books.reopen()


def _has_saved_state(root: Path, profiles: list[BankProfile]) -> bool:
    """True for a complete saved state, False for a fresh directory. Raises in between."""
    names = [f"{profile.id}.sqlite" for profile in profiles]
    names += [_CONTROLS_FILE, _SETTLEMENT_FILE, _SWITCH_FILE]
    missing = [name for name in names if not (root / name).exists()]
    if missing and len(missing) < len(names):
        raise LedgerError(f"{root} holds incomplete saved state: missing {', '.join(missing)}")
    return not missing


def restore_tree(root: Path) -> float:
    """File-level reset used by ``make reset`` when no process is holding the files."""
    import time

    started = time.perf_counter()
    snap = root / "snapshot"
    if not snap.is_dir():
        raise FileNotFoundError(f"no snapshot at {snap}; run make seed first")
    for path in snap.iterdir():
        if path.is_file() and path.name != _WORLD_FILE:
            shutil.copy(path, root / path.name)
    return time.perf_counter() - started


def _load_profiles(directory: Path) -> list[BankProfile]:
    profiles: list[BankProfile] = []
    for path in sorted(directory.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        profile = raw.get("profile", {})
        assert isinstance(profile, dict)
        profiles.append(
            BankProfile(
                id=str(raw["id"]),
                name=str(raw["name"]),
                routing=str(raw["routing"]),
                per_payment_limit_minor=int(profile["per_payment_limit_minor"]),
                daily_limit_minor=int(profile["daily_limit_minor"]),
                step_up_threshold_minor=int(profile["step_up_threshold_minor"]),
                fapi_variant=str(profile.get("fapi_variant", "dpop")),
                controls=parse_controls(raw.get("controls"), str(raw["id"])),
            )
        )
    return profiles


def _load_psp_channels(directory: Path) -> dict[str, str]:
    """The payment channel of each PSP client, from the ``role`` in its profile."""
    channels: dict[str, str] = {}
    for path in sorted(directory.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        role = str(raw["role"])
        if role not in _ROLE_CHANNEL:
            raise LedgerError(f"PSP {raw['id']} has the unknown role {role!r}")
        channels[str(raw["id"])] = _ROLE_CHANNEL[role]
    return channels


def _load_switch(directory: Path) -> tuple[dict[str, int], int, int]:
    registry = yaml.safe_load((directory / "participants.yaml").read_text(encoding="utf-8"))
    rules = yaml.safe_load((directory / "usage_rules.yaml").read_text(encoding="utf-8"))
    assert isinstance(registry, dict)
    assert isinstance(rules, dict)
    defaults = registry.get("defaults", {})
    assert isinstance(defaults, dict)
    limits: dict[str, int] = {}
    for row in registry.get("participants", []):
        assert isinstance(row, dict)
        limits[str(row["routing"])] = int(row["participant_limit_minor"])
    network = int(defaults["network_limit_minor"])
    timeout_s = int(rules.get("receiver_timeout_s", 20))
    return limits, network, timeout_s


def _plain(row: object) -> dict[str, object]:
    assert isinstance(row, dict)
    return {str(key): _jsonable(value) for key, value in row.items()}


def _jsonable(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
