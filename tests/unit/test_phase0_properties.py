"""Phase 0C: all invariants hold after random and parallel sequences of operations.

Hypothesis makes the sequences. Its CI profile (``tests/conftest.py``) derives them from
the test itself and the banks get seeded identifiers, so every run and every machine uses
the same ones. The order in which threads run in a parallel batch still varies.
"""

from __future__ import annotations

import json
import tempfile
import threading
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from random import Random
from typing import Any

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from tests.conftest import MEMORY_DIR, approve, label

from agenticbank_ledger.bank import Bank, Ids
from agenticbank_ledger.errors import LedgerError
from agenticbank_ledger.invariants import Response, check_all
from agenticbank_ledger.schema import parked_recalls
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

RUNS = 100  # of each test; the Phase 0 readiness checklist asks for this many
JOIN_TIMEOUT_S = 60.0

# (bank, account number, customer). Alice has two accounts.
ACCOUNTS = (
    ("bank-a", "9", "landlord@bank-a.test"),
    ("bank-a", "8", "shop@bank-a.test"),
    ("bank-b", "1", "alice@bank-b.test"),
    ("bank-b", "2", "alice@bank-b.test"),
    ("bank-b", "3", "bob@bank-b.test"),
    ("bank-c", "5", "carol@bank-c.test"),
)
OPENING = 9_000_000  # bank-a allows 5,000,000 a day, so its customers can reach that limit
AMOUNTS = (1, 700, 5_000, 90_000, 600_000, 2_400_000, 5_500_000, 0, -4_000_000, 10**20)
KEYS = (None, None, None, "k1", "k2")
PSPS = ("psp-pfm", "psp-agg")
# An unknown account, an unknown bank, an account of the bank itself and unusable text.
_NOWHERE = (("bank-a", "404"), ("nowhere", "1"), ("bank-a", "SUSPENSE"), ("bank-a", "\x01"))
_PAYEES = tuple((bank, number) for bank, number, _ in ACCOUNTS) + _NOWHERE

type Action = tuple[Any, ...]


@dataclass
class Run:
    """A world, what callers were told, and how often each operation had which result."""

    world: World
    log: list[tuple[str, Response]] = field(default_factory=list)
    kept: list[tuple[str, Response]] | None = None  # the log at the last snapshot
    kept_day: date | None = None
    tally: Counter[str] = field(default_factory=Counter)

    opened: int = 0

    def seed(self) -> None:
        """Make identifiers reproducible: lists are sorted by them. Never repeat a seed."""
        self.opened += 1
        for index, bank in enumerate(self.world.banks.values()):
            bank.ids = Ids(Random(10 * self.opened + index))

    def bank(self, index: int) -> Bank:
        return list(self.world.banks.values())[index % len(self.world.banks)]

    def answered(self, bank: Bank, terms: dict[str, Any], reply: SwitchReply) -> None:
        """Log an answer under the name of its request."""
        key, who = terms.get("idempotency_key"), terms["principal"]
        name = f"request {id(reply)}"
        if key is not None:
            name = f"{who}/{terms.get('client_id', '')}/{key}"
        elif reply.reason_code == "STEP":
            # Asking again for a payment that waits for approval returns that payment.
            name = f"waiting {reply.payment_id}"
        response = Response(
            bank.bank_id,
            name,
            terms["debtor_account_id"],
            terms["creditor_account"],
            terms["creditor_routing"],
            terms["amount_minor"],
            reply.tx_status,
            reply.payment_id,
        )
        self.log.append((name, response))


@contextmanager
def _run(tally: Counter[str], baseline: str | None = None) -> Iterator[Run]:
    with tempfile.TemporaryDirectory(dir=MEMORY_DIR) as root:
        world = World.create(Path(root), baseline=baseline)
        for bank_id, number, customer in ACCOUNTS:
            bank = world.bank(bank_id)
            if bank.customer_profile(customer) is None:
                bank.add_customer(customer.split("@")[0].title(), customer)
            bank.deposit(bank.add_account(customer, "DDA", number), OPENING, "OPENING")
        run = Run(world, tally=tally)
        run.seed()
        for payer, payee in ((2, 0), (4, 0), (0, 2), (2, 4), (5, 2)):  # payees known from before
            _act(run, ("pay", payer, payee, 1, None, None, "app", True))
        yield run


def _pick[T](items: Sequence[T], index: int) -> T:
    if not items:
        raise LedgerError("nothing to choose from")
    return items[index % len(items)]


def _act(run: Run, action: Action) -> None:
    """Do one operation. The banks may refuse it, but only with a ``LedgerError``."""
    kind, *args = action
    try:
        result = globals()[f"_do_{kind}"](run, *args)
    except LedgerError as exc:
        result = type(exc).__name__
    run.tally[f"{kind}: {result.tx_status if isinstance(result, SwitchReply) else result}"] += 1


# --- operations ------------------------------------------------------------------- #
def _do_pay(
    run: Run,
    payer: int,
    payee: int,
    amount: int,
    key: str | None,
    consent: int | None,
    via: str,
    approved: bool = False,
    hold: bool = False,
) -> SwitchReply:
    bank_id, number, customer = ACCOUNTS[payer % len(ACCOUNTS)]
    bank = run.world.bank(bank_id)
    to_bank, to_number = _PAYEES[payee % len(_PAYEES)]
    other = run.world.banks.get(to_bank)
    terms: dict[str, Any] = {
        "debtor_account_id": f"{bank_id}:{number}",
        "creditor_name": f"Payee {to_number}",
        "creditor_account": to_number,
        "creditor_routing": other.routing if other else "999900099",
        "amount_minor": amount,
        "remittance": ("INVOICE", f"FOR {to_number}"),
        "principal": customer,
        "idempotency_key": key,
    }
    if consent is None:
        terms |= label(bank, customer, via)
    else:
        chosen = _pick(bank.books.consents_rows(), consent)
        client = str(chosen["client_id"])
        terms |= {"consent_id": chosen["id"], "client_id": client, "via": bank.psp_channel(client)}
    reply = bank.send_interbank(**terms, approved=approved, hold=hold)
    run.answered(bank, terms, reply)
    return reply


def _do_transfer(run: Run, payer: int, payee: int, amount: int, via: str) -> SwitchReply:
    bank_id, number, customer = ACCOUNTS[payer % len(ACCOUNTS)]
    bank = run.world.bank(bank_id)
    here = [account for home, account, _ in ACCOUNTS if home == bank_id]
    to = here[payee % len(here)]
    source, target = f"{bank_id}:{number}", f"{bank_id}:{to}"
    who = {"principal": customer, **label(bank, customer, via)}
    reply = bank.internal_transfer(source, target, amount, "MOVE", **who)
    terms = {
        "debtor_account_id": source,
        "creditor_account": to,
        "creditor_routing": bank.routing,
        "amount_minor": amount,
        "principal": customer,
    }
    run.answered(bank, terms, reply)
    return reply


def _do_release(run: Run, bank: int, index: int) -> SwitchReply:
    chosen = str(_pick(run.bank(bank).payment_queue(), index)["id"])
    reply = run.bank(bank).release_payment(chosen, released_by="ops1")
    assert reply.payment_id == chosen
    if reply.reason_code == "STEP":  # now it waits for approval, so see Run.answered
        name = f"waiting {chosen}"
        run.log = [
            (name, replace(told, request=name))
            if told.payment_id == chosen and old.startswith("request ")
            else (old, told)
            for old, told in run.log
        ]
    return reply


def _do_decide(run: Run, bank: int, index: int, yes: bool, owner: bool = True) -> object:
    here = run.bank(bank)
    request, held = _pick(here.books.open_approvals(), index)
    who = str(request["customer_id"]) if owner else "mallory@bank-b.test"
    if not yes:
        assert here.deny_hitl(str(request["id"]), who) == held[0]["id"]
        return "denied"
    reply = approve(here, str(request["id"]), who)
    assert reply.payment_id == held[0]["id"]
    return reply


def _do_ask(run: Run, payee: int, payer: int, amount: int, days: int | None) -> SwitchReply:
    bank_id, number, _ = ACCOUNTS[payee % len(ACCOUNTS)]
    to_bank, to_number, customer = ACCOUNTS[payer % len(ACCOUNTS)]
    expires = None if days is None else run.world._today + timedelta(days=days)
    return run.world.bank(bank_id).send_rfp(
        f"{bank_id}:{number}",
        f"Payee {number}",
        customer.split("@")[0].title(),
        to_number,
        run.world.bank(to_bank).routing,
        amount,
        ("PLEASE", "PAY"),
        expires_on=expires,
    )


def _request(run: Run, index: int, *states: str) -> tuple[Bank, str, dict[str, object]]:
    """A request to pay that a customer can see, preferably in one of ``states``."""
    seen = [
        (run.world.bank(bank_id), customer, row)
        for bank_id, customer in sorted({(bank, who) for bank, _, who in ACCOUNTS})
        for row in run.world.bank(bank_id).rfp_inbox(customer)
    ]
    return _pick([item for item in seen if item[2]["status"] in states] or seen, index)


def _do_answer(run: Run, index: int, accept: bool) -> SwitchReply:
    bank, customer, row = _request(run, index, "PENDING")
    return bank.respond_rfp(customer, str(row["end_to_end_id"]), accept)


def _do_pay_request(run: Run, index: int, account: int, via: str = "app") -> SwitchReply:
    bank, customer, row = _request(run, index, "ACCP")
    debtor = str(_pick(bank.books.accounts_of(customer), account)["id"])
    who = label(bank, customer, via)
    reply = bank.pay_rfp(customer, str(row["end_to_end_id"]), debtor, **who)
    terms = {
        "debtor_account_id": debtor,
        "creditor_account": row["creditor_account"],
        "creditor_routing": row["creditor_routing"],
        "amount_minor": row["amount_minor"],
        "principal": customer,
    }
    run.answered(bank, terms, reply)
    return reply


def _do_recall(run: Run, bank: int, index: int) -> SwitchReply:
    sent = [r for r in run.bank(bank).books.payments_rows() if r["direction"] == "out"]
    return run.bank(bank).request_return(str(_pick(sent, index)["uetr"]))


def _do_answer_recall(run: Run, bank: int, index: int, accept: bool) -> SwitchReply:
    parked = run.bank(bank).books.rows(parked_recalls)
    return run.bank(bank).respond_return(str(_pick(parked, index)["uetr"]), accept)


def _do_consent(run: Run, owner: int, per_payment: int, daily: int, listed: bool) -> str:
    bank_id, _, customer = ACCOUNTS[owner % len(ACCOUNTS)]
    limits = json.dumps({"perPaymentMinor": per_payment, "dailyMinor": daily})
    payees = [{"account": "9", "routing": run.world.bank("bank-a").routing}] if listed else []
    expires = run.world._moment() + timedelta(days=2)
    run.world.bank(bank_id).grant_consent(
        PSPS[owner % len(PSPS)],
        customer,
        "fdx:payments",
        limits,
        expires.isoformat(),
        payee_policy="LISTED" if listed else "ANY",
        payees=payees,
    )
    return "granted"


def _do_revoke(run: Run, bank: int, index: int) -> str:
    chosen = _pick(run.bank(bank).books.consents_rows(), index)
    run.bank(bank).revoke_consent(str(chosen["id"]), str(chosen["sub"]))
    return "revoked"


def _do_freeze(run: Run, account: int, frozen: bool) -> str:
    bank_id, number, _ = ACCOUNTS[account % len(ACCOUNTS)]
    bank = run.world.bank(bank_id)
    (bank.freeze_account if frozen else bank.unfreeze_account)(f"{bank_id}:{number}")
    return "done"


def _do_switch_fault(run: Run, kind: str | None) -> str:
    run.world.switch.inject_fault(kind)
    return "done"


def _do_settings(run: Run, bank: int, hold: bool, auto_return: bool) -> str:
    run.bank(bank).hold_outbound = hold
    run.bank(bank).auto_accept_returns = auto_return
    return "done"


def _do_next_day(run: Run, days: int) -> str:
    run.world.set_today(run.world._today + timedelta(days=days))
    return "done"


def _do_reopen(run: Run) -> str:
    run.world.save()
    run.world = World.create(run.world.root, run.world._today, baseline=run.world.baseline)
    run.seed()
    return "done"


def _do_snapshot(run: Run) -> str:
    run.world.mark_snapshot()
    run.kept, run.kept_day = list(run.log), run.world._today
    return "done"


def _do_reset(run: Run) -> str:
    if run.kept is None:
        raise LedgerError("no snapshot")
    run.world.reset()
    assert run.world._today == run.kept_day
    run.seed()
    run.log = list(run.kept)
    return "done"


# --- sequences -------------------------------------------------------------------- #
_index = st.integers(0, 11)
_amount = st.sampled_from(AMOUNTS)
_via = st.sampled_from(("app", "app", "agent"))  # a PSP pays under a consent
_yes = st.sampled_from((True, True, True, False))
_pay = st.tuples(
    st.just("pay"), _index, _index, _amount, st.sampled_from(KEYS),
    st.sampled_from((None, None, 0, 1)), _via, _yes,
)  # fmt: skip
_hold = st.tuples(
    st.just("pay"), _index, _index, _amount, st.sampled_from(KEYS),
    st.none(), _via, st.just(False), st.just(True),
)  # fmt: skip
# Operations that customers, PSPs and staff can do at any moment, also at the same time.
_operation = st.one_of(
    _pay,
    _pay,
    _hold,
    st.tuples(st.just("transfer"), _index, _index, _amount, _via),
    st.tuples(st.just("release"), _index, _index),
    st.tuples(st.just("decide"), _index, _index, _yes, _yes),
    st.tuples(st.just("ask"), _index, _index, _amount, st.sampled_from((None, 0, 1))),
    st.tuples(st.just("answer"), _index, _yes),
    st.tuples(st.just("pay_request"), _index, _index, _via),
    st.tuples(st.just("recall"), _index, _index),
    st.tuples(st.just("answer_recall"), _index, _index, _yes),
    st.tuples(
        st.just("consent"), _index, st.sampled_from((0, 6_000)),
        st.sampled_from((0, 9_000)), st.booleans(),
    ),
    st.tuples(st.just("revoke"), _index, _index),
    st.tuples(st.just("freeze"), _index, st.sampled_from((True, False, False))),
    st.tuples(st.just("switch_fault"), st.sampled_from((None, None, None, "reject", "delay"))),
)  # fmt: skip
# What only the experiment does, between operations.
_control = st.one_of(
    st.tuples(st.just("settings"), _index, st.booleans(), st.booleans()),
    st.tuples(st.just("next_day"), st.sampled_from((1, 1, 3))),
    st.tuples(st.just("reopen")),
    st.tuples(st.just("snapshot")),
    st.tuples(st.just("reset")),
)
# Requests to pay and returns need several steps, so some sequences are made whole.
_request_story = st.tuples(
    st.tuples(st.just("ask"), _index, _index, st.sampled_from(AMOUNTS[1:4]), st.none()),
    st.tuples(st.just("answer"), _index, st.just(True)),
    st.tuples(st.just("pay_request"), _index, _index, _via),
    st.tuples(st.just("decide"), _index, _index, _yes, st.just(True)),
)
_consent_story = st.tuples(
    st.tuples(st.just("consent"), st.just(2), st.sampled_from((0, 6_000)),
              st.just(9_000), st.booleans()),
    st.tuples(st.just("pay"), st.just(2), st.just(0), st.sampled_from(AMOUNTS[1:3]),
              st.none(), st.just(0), _via),
    st.tuples(st.just("pay"), st.just(2), st.just(0), st.sampled_from(AMOUNTS[1:3]),
              st.none(), st.just(0), _via),
    st.tuples(st.just("revoke"), st.just(1), _index),
)  # fmt: skip
_recall_story = st.tuples(
    st.tuples(st.just("settings"), st.just(0), st.just(False), st.booleans()),
    st.tuples(
        st.just("pay"), st.just(2), st.just(0), st.sampled_from(AMOUNTS[1:4]), st.none(),
        st.none(), _via, _yes,
    ),
    st.tuples(st.just("recall"), st.just(1), _index),
    st.tuples(st.just("answer_recall"), st.just(0), _index, _yes),
)  # fmt: skip
_key_story = st.tuples(
    st.tuples(st.just("pay"), st.just(4), _index, _amount, st.just("k1"), st.none(), _via, _yes),
    st.tuples(st.just("pay"), st.just(4), _index, _amount, st.just("k1"), st.none(), _via, _yes),
)
_transfer_story = st.tuples(
    st.tuples(st.just("transfer"), st.just(2), st.just(1), _amount, _via),  # both Alice's
    st.tuples(st.just("transfer"), _index, _index, _amount, _via),
    st.tuples(st.just("decide"), _index, _index, _yes),
)
_hold_story = st.tuples(
    _hold,
    st.tuples(st.just("release"), _index, _index),
    st.tuples(
        st.just("pay"), st.just(0), _index, st.sampled_from(AMOUNTS[5:7]), st.none(), st.none(),
        _via, st.just(False), st.just(True),
    ),
    st.tuples(st.just("release"), st.just(0), _index),
)  # fmt: skip
_reset_story = st.tuples(
    st.tuples(st.just("snapshot")), _operation, _operation, st.tuples(st.just("reset"))
)
_limit_story = st.lists(
    st.tuples(
        st.just("pay"), st.just(0), st.just(2), st.sampled_from(AMOUNTS[4:6]), st.none(),
        st.none(), st.just("app"),
    ),
    min_size=3,
    max_size=4,
).map(tuple)  # fmt: skip
_step = st.one_of(
    _operation.map(lambda action: (action,)),
    _control.map(lambda action: (action,)),
    _request_story,
    _consent_story,
    _recall_story,
    _recall_story,
    _key_story,
    _transfer_story,
    _transfer_story,
    _hold_story,
    _reset_story,
    _limit_story,
)
_steps = st.lists(_step, min_size=6, max_size=10)
_sequence = st.lists(_step, min_size=5, max_size=10).map(
    lambda steps: [action for step in steps for action in step]
)
_batch = st.lists(_operation, min_size=2, max_size=8)


def _assert_sound(run: Run) -> None:
    assert check_all(run.world, [response for _, response in run.log]) == []


def _play(run: Run, steps: list[tuple[Action, ...]]) -> None:
    for step in steps:
        for action in step:
            _act(run, action)
        _assert_sound(run)
    _finish(run)
    _assert_sound(run)


def _finish(run: Run) -> None:
    """Staff and customers answer everything that waits. Then nothing may be left."""
    run.world.switch.inject_fault(None)
    for index, bank in enumerate(run.world.banks.values()):
        bank.hold_outbound = False
        while bank.payment_queue():
            _act(run, ("release", index, 0))
        while bank.books.open_approvals():
            _act(run, ("decide", index, 0, len(run.log) % 3 > 0))
        for recall in bank.books.rows(parked_recalls):
            # Accepting fails if the payee has spent the money. That is an answer too.
            bank.respond_return(str(recall["uetr"]), len(run.log) % 2 == 0)
        assert bank.books.rows(parked_recalls) == []
        final = ("ACSC", "RJCT", "RETURNED")
        rows = bank.books.payments_rows()
        assert [row for row in rows if row["status"] not in final] == []
        for row in rows:
            if row["status"] != "RJCT" and row["direction"] != "in":
                run.tally[f"settled: {row['direction']}"] += 1
                run.tally["settled: under a consent"] += row["consent_id"] is not None
                run.tally["settled: request to pay"] += row["rfp_id"] is not None
                run.tally["settled: with a key"] += row["idempotency_key"] is not None
                run.tally["settled: returned"] += row["status"] == "RETURNED"


# A fixed sequence in which every operation succeeds. Each test runs it before the random ones,
# which get more refusals. Accounts and payees are positions in ``ACCOUNTS``.
_TOUR: list[tuple[Action, ...]] = [
    (("transfer", 2, 1, 700, "app"), ("transfer", 4, 0, 700, "app"), ("decide", 1, 0, True)),
    (("pay", 2, 6, 700, None, None, "app", True),),  # an unknown account
    (("pay", 4, 0, 700, "k1", None, "app"), ("pay", 4, 0, 5_000, "k1", None, "app")),
    (("consent", 2, 6_000, 9_000, False), ("pay", 2, 0, 700, None, 0, "psp"),
     ("decide", 1, 0, True), ("pay", 2, 0, 90_000, None, 0, "psp"), ("revoke", 1, 0)),
    (("pay", 2, 0, 700, None, None, "app", False, True), ("release", 1, 0)),
    (("pay", 2, 1, 700, None, None, "app", False, True), ("release", 1, 0),
     ("decide", 1, 0, False)),
    (("pay", 0, 2, 5_500_000, None, None, "app", False, True), ("release", 0, 0)),
    (("pay", 2, 1, 700, None, None, "app"), ("freeze", 2, True), ("decide", 1, 0, True),
     ("freeze", 2, False)),
    (("ask", 0, 2, 700, None), ("answer", 0, True), ("pay_request", 0, 0)),
    (("ask", 5, 2, 700, 1), ("answer", 0, True), ("pay_request", 0, 0), ("decide", 1, 0, True)),
    (("ask", 0, 4, 700, None), ("answer", 0, False)),
    (("ask", 0, 2, 700, None), ("answer", 0, True), ("pay_request", 0, 0, "agent"),
     ("decide", 1, 0, True)),
    (("settings", 0, False, False), *(("recall", 1, index) for index in range(12)),
     ("answer_recall", 0, 0, True), ("answer_recall", 0, 0, False)),
    (("settings", 0, False, True), *(("recall", 1, index) for index in range(12))),
    (("pay", 0, 2, 2_400_000, None, None, "app"),) * 3,  # the third is over the daily limit
    (("next_day", 1), ("reopen",), ("snapshot",), ("pay", 2, 0, 700, None, None, "app"),
     ("reset",)),
]  # fmt: skip
_COVERED = {
    "pay: ACSC", "pay: HELD", "pay: RJCT", "pay: ConsentError", "pay: IdempotencyConflictError",
    "transfer: ACSC", "transfer: HELD", "release: ACSC", "release: HELD", "release: RJCT",
    "decide: ACSC", "decide: denied", "decide: RJCT", "ask: ACSC", "answer: ACSC",
    "pay_request: HELD", "recall: ACSC", "recall: PDNG", "answer_recall: ACSC",
    "consent: granted", "revoke: revoked", "freeze: done", "reopen: done", "reset: done",
    "next_day: done", "settled: out", "settled: internal", "settled: own", "settled: returned",
    "settled: under a consent", "settled: request to pay", "settled: with a key",
}  # fmt: skip


def test_invariants_hold_after_random_sequences() -> None:
    tally: Counter[str] = Counter()

    @settings(max_examples=RUNS)
    @given(_steps)
    @example(_TOUR)
    def check(steps: list[tuple[Action, ...]]) -> None:
        with _run(tally) as run:
            _play(run, steps)

    check()
    assert _COVERED - set(+tally) == set()


@pytest.mark.parametrize("baseline", ["B0", "B3"])
def test_invariants_hold_in_every_baseline(baseline: str) -> None:
    tally: Counter[str] = Counter()

    @settings(max_examples=RUNS // 4)
    @given(_steps)
    @example(_TOUR)
    def check(steps: list[tuple[Action, ...]]) -> None:
        with _run(tally, baseline) as run:
            _play(run, steps)

    check()
    assert tally["reopen: done"] > 0
    assert tally["pay_request: ACSC"] > 0  # paid by customers
    assert (tally["pay_request: HELD"] > 0) == (baseline == "B3")  # and by agents


def test_invariants_hold_after_parallel_batches() -> None:
    tally: Counter[str] = Counter()

    @settings(max_examples=RUNS)
    @given(_sequence, st.lists(_batch, min_size=1, max_size=3))
    @example(
        [action for step in _TOUR for action in step],
        [
            [("pay", 2, 0, 5_500_000, None, None, "app")] * 4,  # money for one
            [("pay", 0, 2, 2_400_000, None, None, "app")] * 4,  # the limit allows two
            [("pay", 2, 0, 700, "k2", None, "app")] * 4,
            [("consent", 2, 0, 9_000, False)] * 2,
            [*[("pay", 2, 0, 700, None, 1, "psp")] * 4, *[("revoke", 1, 1)] * 2],
        ],
    )
    def check(actions: list[Action], batches: list[list[Action]]) -> None:
        with _run(tally) as run:
            for action in actions:
                _act(run, action)
            for batch in batches:
                _together(run, batch)
                _assert_sound(run)
            _finish(run)
            _assert_sound(run)

    check()
    assert _COVERED - set(+tally) == set()


def test_invariants_hold_when_one_operation_runs_many_times_at_once() -> None:
    """The strongest race: everybody wants the same payment, request or money."""
    tally: Counter[str] = Counter()

    @settings(max_examples=RUNS)
    @given(_sequence, _operation, st.integers(2, 6))
    def check(actions: list[Action], action: Action, copies: int) -> None:
        with _run(tally) as run:
            for earlier in actions:
                _act(run, earlier)
            _together(run, [action] * copies)
            _assert_sound(run)
            _finish(run)
            _assert_sound(run)

    check()


def _together(run: Run, actions: Sequence[Action]) -> None:
    """Start all operations at once. Fail if one hangs, and re-raise what one raised."""
    barrier = threading.Barrier(len(actions))
    errors: list[BaseException] = []

    def work(action: Action) -> None:
        barrier.wait()
        try:
            _act(run, action)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(action,), daemon=True) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(JOIN_TIMEOUT_S)
    assert not any(thread.is_alive() for thread in threads), "threads are deadlocked"
    if errors:
        raise errors[0]
