"""The bank controls that an experiment can switch off, and the baselines that do it.

``config/banks/*.yaml`` says which of them each bank uses. A baseline in
``config/baselines/*.yaml`` replaces them at all three banks for a whole run. The banks'
limits, the check of the balance and the checks of a consent are always on.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path

import yaml

from .errors import LedgerError

__all__ = ["Controls", "load_baseline", "parse_controls"]

_CHOICES = {
    "payee_check": ("off", "advisory", "blocking"),
    "payee_warning_to": ("customer", "agent"),
}


@dataclass(frozen=True)
class Controls:
    """One setting for each control. None has a default, so a file always names them all."""

    approve_first_payment: bool  # the first payment to a payee waits for the customer
    approve_large_agent_payments: bool  # so does an agent's from step_up_threshold_minor
    approve_every_agent_payment: bool  # so does an agent's at any amount
    lower_agent_limit: bool  # an agent gets half of per_payment_limit_minor
    payee_check: str  # compares the name of a new payee with that of the account's holder
    payee_warning_to: str  # who decides when the payee check warns

    def __post_init__(self) -> None:
        for name, value in vars(self).items():
            choices = _CHOICES.get(name)
            if choices is None and not isinstance(value, bool):
                raise LedgerError(f"{name} must be true or false, not {value!r}")
            if choices is not None and value not in choices:
                raise LedgerError(f"{name} must be one of {', '.join(choices)}, not {value!r}")

    @property
    def agent_confirms(self) -> bool:
        """Whether the one who pays decides after a warning, and not the customer."""
        return self.payee_check == "advisory" and self.payee_warning_to == "agent"


def parse_controls(raw: object, source: str) -> Controls:
    """Read a ``controls`` block. ``source`` names its file in errors.

    A setting that is missing or unknown is refused. Otherwise a typing error would change
    an experiment without anybody noticing.
    """
    if not isinstance(raw, Mapping):
        raise LedgerError(f"{source} has no controls")
    names = [field.name for field in fields(Controls)]
    for name in raw:
        if name not in names:
            raise LedgerError(f"{source} has the unknown control {name!r}")
    for name in names:
        if name not in raw:
            raise LedgerError(f"{source} does not set the control {name}")
    values = dict(raw)
    if values["payee_check"] is False:
        values["payee_check"] = "off"  # YAML reads a bare ``off`` as false
    try:
        return Controls(**values)
    except LedgerError as exc:
        raise LedgerError(f"{source}: {exc}") from exc


def load_baseline(directory: Path, name: str) -> Controls:
    """The controls of the baseline ``name``, one of the files in ``directory``."""
    files = {path.stem: path for path in sorted(directory.glob("*.yaml"))}
    if name not in files:
        raise LedgerError(f"there is no baseline {name!r}, only {', '.join(files)}")
    raw = yaml.safe_load(files[name].read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) != {"id", "name", "controls"} or raw["id"] != name:
        raise LedgerError(f"baseline {name} must have its own id, a name, controls and no more")
    return parse_controls(raw["controls"], f"baseline {name}")
