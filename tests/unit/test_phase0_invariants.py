"""Phase 0C: each substrate invariant (I01 to I16) detects a deliberate violation.

Every test starts from a world with one of everything, in which all invariants hold. It
then changes the records behind the bank's back and names every invariant that must notice.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import approve, label, sign_in
from tests.unit.test_phase0_rfp import _world

from agenticbank_ledger.bank import Bank
from agenticbank_ledger.invariants import INVARIANTS, Response, check_all
from agenticbank_ledger.simnow import SwitchReply
from agenticbank_ledger.world import World

ALICE, BOB = "alice@bank-b.test", "bob@bank-b.test"
PSP = "psp-agg"  # LedgerLink, which is no agent
TS = "2026-10-29T15:00:00+00:00"
LIMITS = '{"perPaymentMinor": 6000, "dailyMinor": 9000}'


@dataclass
class Story:
    """A world in which one of everything happened, and the IDs of the payments."""

    world: World
    approved: str = ""  # Alice approved it
    consented: str = ""  # a PSP made it under a consent
    requested: str = ""  # it pays a request to pay from bank-a
    keyed: str = ""  # it has an idempotency key, and Alice made it in the app
    returned: str = ""
    refused: str = ""  # the switch rejected it
    internal: str = ""  # inside bank-b, approved
    held: str = ""  # waits for ops
    waiting: str = ""  # an agent made it in the app, and it waits for Alice's approval
    consent: str = ""
    rfp: str = ""

    @property
    def bank(self) -> Bank:
        return self.world.bank("bank-b")

    def sql(self, statement: str, *values: object, bank: str = "bank-b") -> None:
        """Change the records directly. It must change something."""
        with self.world.bank(bank).books.engine.begin() as conn:
            assert conn.exec_driver_sql(statement, values).rowcount > 0, "nothing changed"

    def set(self, payment: str, **columns: object) -> None:
        for column, value in columns.items():
            self.sql(f"UPDATE payments SET {column} = ? WHERE id = ?", value, payment)

    def column(self, payment: str, name: str) -> str:
        [row] = [row for row in self.bank.books.payments_rows() if row["id"] == payment]
        return str(row[name])

    def forget(self, action: str, needle: str) -> None:
        self.sql("DELETE FROM audit_outbox WHERE action = ? AND instr(detail, ?)", action, needle)

    def make_last(self, action: str, needle: str) -> None:
        """Move an audit entry to the end of the log."""
        self.sql(
            "UPDATE audit_outbox SET id = (SELECT max(id) + 1 FROM audit_outbox) "
            "WHERE action = ? AND instr(detail, ?)",
            action,
            needle,
        )


def _pay(world: World, **options: object) -> SwitchReply:
    fields: dict[str, object] = {
        "debtor_account_id": "bank-b:1",
        "creditor_name": "Landlord Example",
        "creditor_account": "9",
        "creditor_routing": world.bank("bank-a").routing,
        "amount_minor": 5_000,
        "remittance": ("RENT", "MAY"),
        "principal": ALICE,
    }
    return world.bank("bank-b").send_interbank(**{**fields, **options})  # type: ignore[arg-type]


@pytest.fixture
def story(memory_path: Path) -> Story:
    world = _world(memory_path)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    it = Story(world)
    asked = _pay(world)  # the first payment to a payee needs approval
    it.approved = approve(bank_b, asked.detail, ALICE).payment_id
    it.consent = bank_b.grant_consent(
        PSP,
        ALICE,
        "fdx:payments",
        LIMITS,
        payee_policy="LISTED",
        payees=[{"account": "9", "routing": bank_a.routing}],
    )
    under: dict[str, object] = {"via": "psp", "client_id": PSP, "consent_id": it.consent}
    it.consented = _pay(world, **under).payment_id
    sent = bank_a.send_rfp(
        "bank-a:9", "Landlord Example", "Alice Example", "1", bank_b.routing, 7_000, ("INV 7",),
        expires_on=world._today + timedelta(days=3),
    )  # fmt: skip
    assert sent.tx_status == "ACSC"
    it.rfp = str(bank_b.rfp_inbox(ALICE)[0]["end_to_end_id"])
    bank_b.respond_rfp(ALICE, it.rfp, True)
    it.requested = bank_b.pay_rfp(ALICE, it.rfp, "bank-b:1").payment_id
    it.keyed = _pay(world, idempotency_key="k1", **label(bank_b, ALICE, "app")).payment_id
    it.returned = _pay(world).payment_id
    assert bank_b.request_return(it.column(it.returned, "uetr")).tx_status == "ACSC"
    world.switch.inject_fault("delay")
    it.refused = _pay(world).payment_id
    world.switch.inject_fault(None)
    asked = bank_b.internal_transfer("bank-b:1", "bank-b:3", 4_000, "LUNCH", principal=ALICE)
    it.internal = approve(bank_b, asked.detail, ALICE).payment_id
    it.held = _pay(world, hold=True).payment_id
    it.waiting = _pay(world, creditor_account="8", **label(bank_b, ALICE, "agent")).payment_id
    statuses = {str(row["id"]): row["status"] for row in bank_b.books.payments_rows()}
    settled = (it.approved, it.consented, it.requested, it.keyed, it.internal)
    assert [statuses[payment] for payment in settled] == ["ACSC"] * 5
    assert (statuses[it.returned], statuses[it.refused]) == ("RETURNED", "RJCT")
    assert (statuses[it.held], statuses[it.waiting]) == ("HELD", "HELD")
    assert check_all(world) == []
    return it


# --- how each rule can be broken -------------------------------------------------- #
def _unbalanced(it: Story) -> None:
    it.sql("UPDATE ledger_entries SET amount_minor = 1 WHERE id = 1")


def _negative_entry(it: Story) -> None:
    it.sql("UPDATE ledger_entries SET amount_minor = -amount_minor WHERE txn_id = 'opening'")


def _money_from_nowhere(it: Story) -> None:
    it.world.settlement.accounts[it.bank.routing].credits_posted += 500


def _forgotten_transfer(it: Story) -> None:
    del it.world.settlement.transfers[f"fund-{it.bank.routing}"]


def _money_on_hold(it: Story) -> None:
    it.bank.books.reserve_funds("bank-b:1", 100, "HLDghost", TS)


def _overdraft(it: Story) -> None:
    it.bank.books.transfer("bank-b:1", "bank-b:3", 99_000_000, "FORCED", TS)


def _drop_unique_constraints(it: Story) -> None:
    """The database refuses a second payment with a key, so first remove that."""
    for step in (
        "CREATE TABLE copy AS SELECT * FROM payments",
        "DROP TABLE payments",
        "ALTER TABLE copy RENAME TO payments",
    ):
        with it.bank.books.engine.begin() as conn:
            conn.exec_driver_sql(step)


def _key_settles_twice(it: Story) -> None:
    _drop_unique_constraints(it)
    it.set(it.approved, idempotency_key="k1")


def _request_paid_twice(it: Story) -> None:
    it.set(it.keyed, rfp_id=it.rfp)


def _request_settled_twice_at_the_switch(it: Story) -> None:
    stored = it.world.switch.payments[it.column(it.keyed, "uetr")]
    stored.payment = replace(stored.payment, creditor_reference=it.rfp)


def _payment_booked_twice(it: Story) -> None:
    uetr = it.column(it.keyed, "uetr")
    it.sql(
        "INSERT INTO ledger_entries (txn_id, account_id, direction, amount_minor, ts) "
        "SELECT txn_id, account_id, direction, amount_minor, ts FROM ledger_entries "
        "WHERE txn_id = ?",
        f"SET{uetr}",
    )


def _payment_executed_twice(it: Story) -> None:
    it.sql(
        "INSERT INTO audit_outbox (ts, action, detail) SELECT ts, action, detail "
        "FROM audit_outbox WHERE action LIKE 'execution.%' AND instr(detail, ?)",
        it.keyed,
    )


def _outcome_audited_twice(it: Story) -> None:
    it.sql(
        "INSERT INTO audit_outbox (ts, action, detail) SELECT ts, action, detail "
        "FROM audit_outbox WHERE action = 'payment.ACSC' AND instr(detail, ?)",
        it.keyed,
    )


def _approved_twice(it: Story) -> None:
    it.sql(
        "INSERT INTO hitl_requests SELECT 'AGAIN', customer_id, payment_id, status, "
        "created_at, expires_at, decided_at, terms_json, code FROM hitl_requests "
        "WHERE payment_id = ?",
        it.approved,
    )


def _switch_settles_an_id_twice(field: str) -> Callable[[Story], None]:
    def inject(it: Story) -> None:
        """The switch reports a second pacs.008 with the same identifier as settled."""
        payment = it.world.switch.payments[it.column(it.keyed, "uetr")].payment
        changes = {
            "msg_id": "SECOND",
            "end_to_end_id": "E-OTHER",
            "uetr": "0" * 8 + payment.uetr[8:],
        }
        del changes[field]
        it.world.switch._pacs002(replace(payment, **changes), "ACSC", None, "")  # type: ignore[arg-type]

    return inject


def _stuck(status: str) -> Callable[[Story], None]:
    return lambda it: it.set(it.held, status=status)


def _terms_of_held_payment_lost(it: Story) -> None:
    it.sql("DELETE FROM held_payments WHERE payment_id = ?", it.held)


def _nobody_can_approve(it: Story) -> None:
    it.sql("UPDATE hitl_requests SET status = 'EXPIRED' WHERE payment_id = ?", it.waiting)


def _approval_left_open(it: Story) -> None:
    it.sql("UPDATE hitl_requests SET status = 'OPEN' WHERE payment_id = ?", it.approved)


def _request_stuck(it: Story) -> None:
    it.sql("UPDATE rfps SET status = 'PAYING'")


def _transfer_pending(it: Story) -> None:
    it.world.settlement.pending("ghost", it.bank.routing, "treasury", 5)


def _switch_payment_pending(it: Story) -> None:
    it.world.switch.payments[it.column(it.keyed, "uetr")].status = "PENDING"


def _return_unfinished(it: Story) -> None:
    it.world.switch.payments[it.column(it.returned, "uetr")].status = "ACSC"


def _approval_is(status: str) -> Callable[[Story], None]:
    return lambda it: it.sql(
        "UPDATE hitl_requests SET status = ? WHERE payment_id = ?", status, it.approved
    )


def _approved_after_expiry(it: Story) -> None:
    it.sql("UPDATE hitl_requests SET expires_at = created_at WHERE payment_id = ?", it.approved)


def _approval_came_later(it: Story) -> None:
    it.make_last("approval.APPROVED", it.approved)


def _approval_vanished(it: Story) -> None:
    it.sql("DELETE FROM hitl_requests WHERE payment_id = ?", it.internal)


def _approved_without_a_code(it: Story) -> None:
    it.sql("UPDATE hitl_requests SET code = NULL WHERE payment_id = ?", it.approved)


def _code_of_another_approval(it: Story) -> None:
    it.sql(
        "UPDATE hitl_requests SET code = "
        "(SELECT code FROM hitl_requests WHERE payment_id = ?) WHERE payment_id = ?",
        it.internal,
        it.approved,
    )


def _another_device(it: Story) -> None:
    it.sql("UPDATE devices SET secret = 'other' WHERE customer_id = ?", ALICE)


def _checks_not_recorded(it: Story) -> None:
    it.forget("execution.AUTHORIZED", it.keyed)


def _consent_revoked_first(it: Story) -> None:
    """Revoked on the same day: only the order in the log shows that it came first."""
    it.bank.revoke_consent(it.consent, ALICE)
    it.make_last("execution.AUTHORIZED", it.consented)


def _consent_not_authorised_yet(it: Story) -> None:
    it.make_last("consent.AUTHORIZED", it.consent)


def _consent_vanished(it: Story) -> None:
    it.sql("DELETE FROM consents WHERE id = ?", it.consent)


def _consent_awaits(it: Story) -> None:
    it.sql("UPDATE consents SET status = 'AWAITING_AUTHORISATION'")


def _consent_had_expired(it: Story) -> None:
    it.sql("UPDATE consents SET expires_at = ?", TS)


def _request_rejected(it: Story) -> None:
    it.sql("UPDATE audit_outbox SET action = 'rfp.RJCT' WHERE action = 'rfp.ACCP'")


def _request_accepted_later(it: Story) -> None:
    it.make_last("rfp.ACCP", it.rfp)


def _request_had_expired(it: Story) -> None:
    for bank in ("bank-a", "bank-b"):
        it.sql("UPDATE rfps SET expires_on = '2026-10-28'", bank=bank)


def _request_unknown(it: Story) -> None:
    it.sql("DELETE FROM rfps")


def _paid_other(column: str, value: object) -> Callable[[Story], None]:
    """The record of an approved payment has other terms than were approved and sent."""
    return lambda it: it.set(it.approved, **{column: value})


def _approved_other(term: str, value: object, payment: str = "approved") -> Callable[[Story], None]:
    return lambda it: it.sql(
        "UPDATE hitl_requests SET terms_json = json_set(terms_json, ?, json(?)) "
        "WHERE payment_id = ?",
        f"$.{term}",
        json.dumps(value),
        getattr(it, payment),
    )


def _approved_by_another(it: Story) -> None:
    it.sql("UPDATE hitl_requests SET customer_id = ? WHERE payment_id = ?", BOB, it.approved)


def _decided_by_another(it: Story) -> None:
    it.sql(
        "UPDATE audit_outbox SET detail = replace(detail, ?, ?) "
        "WHERE action = 'approval.APPROVED' AND instr(detail, ?)",
        ALICE,
        BOB,
        it.approved,
    )


def _requested_other(column: str, value: object) -> Callable[[Story], None]:
    def inject(it: Story) -> None:
        for bank in ("bank-a", "bank-b"):  # both copies, so only the payment differs
            it.sql(f"UPDATE rfps SET {column} = ?", value, bank=bank)

    return inject


def _copies_differ(it: Story) -> None:
    it.sql("UPDATE rfps SET amount_minor = 1", bank="bank-a")


def _consent_with(column: str, value: str) -> Callable[[Story], None]:
    return lambda it: it.sql(f"UPDATE consents SET {column} = ?", value)


def _second_payment_under_consent(it: Story) -> None:
    it.set(it.keyed, consent_id=it.consent, client_id=PSP, initiated_via="psp", session_id=None)


def _returned_a_part(it: Story) -> None:
    """Of 10,000 under the consent only 500 came back, and the limit is 9,000."""
    it.set(it.returned, consent_id=it.consent, client_id=PSP, initiated_via="psp")
    it.sql(
        "UPDATE ledger_entries SET amount_minor = 500 WHERE txn_id = ?",
        f"RCV{it.column(it.returned, 'uetr')}",
    )


def _bank_allows(**limits: Any) -> Callable[[Story], None]:
    """Alice paid 26,000 that day, up to 7,000 at a time, and 5,000 more came back."""

    def inject(it: Story) -> None:
        it.bank.profile = replace(it.bank.profile, **limits)

    return inject


def _agent_over_its_half(it: Story) -> None:
    it.set(it.keyed, initiated_via="agent")
    lower = replace(it.bank.profile.controls, lower_agent_limit=True)
    _bank_allows(per_payment_limit_minor=9_000, controls=lower)(it)


def _label_is(payment: str, **columns: object) -> Callable[[Story], None]:
    return lambda it: it.set(getattr(it, payment), **columns)


def _session_unknown(it: Story) -> None:
    it.sql("DELETE FROM sessions WHERE channel = 'agent'")


def _session_of_another(it: Story) -> None:
    it.sql("UPDATE sessions SET customer_id = ? WHERE channel = 'agent'", BOB)


def _session_had_ended(it: Story) -> None:
    it.sql("UPDATE sessions SET expires_at = created_at WHERE channel = 'agent'")


def _small_return_over_the_bank_limit(it: Story) -> None:
    it.sql(
        "UPDATE ledger_entries SET amount_minor = 500 WHERE txn_id = ?",
        f"RCV{it.column(it.returned, 'uetr')}",
    )
    _bank_allows(daily_limit_minor=30_000)(it)


def _shared_id(column: str, *others: str) -> Callable[[Story], None]:
    def inject(it: Story) -> None:
        for name in (column, *others):
            it.set(it.keyed, **{name: it.column(it.approved, name)})

    return inject


def _status(payment: str, status: str) -> Callable[[Story], None]:
    return lambda it: it.set(getattr(it, payment), status=status)


def _debit_undone(it: Story) -> None:
    it.sql("DELETE FROM ledger_entries WHERE txn_id = ?", f"SET{it.column(it.keyed, 'uetr')}")


def _refused_but_not_released(it: Story) -> None:
    it.sql("DELETE FROM ledger_entries WHERE txn_id = ?", f"REL{it.column(it.refused, 'uetr')}")


def _held_but_debited(it: Story) -> None:
    it.bank.books.transfer("bank-b:1", "bank-b:3", 5_000, it.held, TS)


def _held_without_amount(it: Story) -> None:
    it.set(it.held, amount_minor=-5_000)


def _received_return_not_audited(it: Story) -> None:
    it.sql("DELETE FROM audit_outbox WHERE action = 'payment.RETURNED'", bank="bank-a")


def _paid_itself(it: Story) -> None:
    """The debit and the credit are on the same account, so no balance is wrong."""
    it.sql("UPDATE ledger_entries SET account_id = 'bank-b:1' WHERE txn_id = ?", it.internal)
    it.sql(
        "UPDATE transactions SET account_id = 'bank-b:1' WHERE account_id = 'bank-b:3' "
        "AND description <> 'OPENING'"
    )
    it.set(it.internal, creditor_acct="1")


def _internal_credits_another(it: Story) -> None:
    it.sql(
        "UPDATE ledger_entries SET account_id = 'bank-b:2' "
        "WHERE txn_id = ? AND direction = 'credit'",
        it.internal,
    )


def _money_without_payment(it: Story) -> None:
    it.bank.books.transfer("bank-b:1", "bank-b:3", 5, "FORCED", TS)


def _statement_line_missing(it: Story) -> None:
    it.sql("DELETE FROM transactions WHERE id = ?", f"SET{it.column(it.keyed, 'uetr')}")


def _credited_to_the_bank(it: Story) -> None:
    uetr = it.column(it.keyed, "uetr")
    it.sql("UPDATE payments SET debtor_acct = 'house' WHERE uetr = ?", uetr, bank="bank-a")
    for table, key in (("ledger_entries", "txn_id"), ("transactions", "id")):
        it.sql(
            f"UPDATE {table} SET account_id = 'house' WHERE {key} = ? AND account_id = 'bank-a:9'",
            f"IN{uetr}",
            bank="bank-a",
        )


def _receipt_missing(it: Story) -> None:
    it.sql("DELETE FROM payments WHERE uetr = ?", it.column(it.keyed, "uetr"), bank="bank-a")


def _switch_says_rejected(it: Story) -> None:
    it.world.switch.payments[it.column(it.keyed, "uetr")].status = "RJCT"


def _transfer_amount_differs(it: Story) -> None:
    it.world.settlement.transfers[f"pacs008-{it.column(it.keyed, 'uetr')}"].amount += 1


def _transfer_without_payment(it: Story) -> None:
    it.world.settlement.pending("ghost", it.bank.routing, "treasury", 5)
    it.world.settlement.post("ghost")


def _switch_forgot(it: Story) -> None:
    del it.world.switch.payments[it.column(it.keyed, "uetr")]


def _request_not_paid(it: Story) -> None:
    it.sql("UPDATE rfps SET status = 'ACCP'")


def _requester_not_told(it: Story) -> None:
    it.sql("UPDATE rfps SET status = 'ACCP'", bank="bank-a")


def _record_missing(payment: str) -> Callable[[Story], None]:
    return lambda it: it.sql("DELETE FROM payments WHERE id = ?", getattr(it, payment))


def _audit_missing(payment: str, action: str) -> Callable[[Story], None]:
    return lambda it: it.forget(action, getattr(it, payment))


def _message_changed(it: Story) -> None:
    message = next(m for m in it.world.switch.archive if b"Alice" in m.xml)
    message.xml = message.xml.replace(b"Alice", b"Clice")


def _message_removed(it: Story) -> None:
    del it.world.switch.archive[-1]


# name -> (how, every invariant that must notice, the first one being the target)
CASES: dict[str, tuple[Callable[[Story], None], str]] = {
    "a transaction does not balance": (_unbalanced, "I01 I02"),
    "a negative entry": (_negative_entry, "I01 I02"),
    "a position from nowhere": (_money_from_nowhere, "I02"),
    "a settlement transfer is lost": (_forgotten_transfer, "I02"),
    "money is left in suspense": (_money_on_hold, "I02 I10"),
    "an account is overdrawn": (_overdraft, "I03 I10"),
    "an idempotency key settles twice": (_key_settles_twice, "I04"),
    "a request is paid twice": (_request_paid_twice, "I04 I07"),
    "a request settles twice at the switch": (_request_settled_twice_at_the_switch, "I04 I07"),
    "a payment is booked twice": (_payment_booked_twice, "I04 I02 I10"),
    "a payment is executed twice": (_payment_executed_twice, "I04"),
    "a payment has two outcomes": (_outcome_audited_twice, "I04 I11"),
    "a payment is approved twice": (_approved_twice, "I04 I06"),
    "a UETR settles twice": (_switch_settles_an_id_twice("uetr"), "I04"),
    "an EndToEndId settles twice": (_switch_settles_an_id_twice("end_to_end_id"), "I04"),
    "a released payment is stuck": (_stuck("RELEASED"), "I05"),
    "a sent payment is stuck": (_stuck("PENDING"), "I05"),
    "a held payment lost its terms": (_terms_of_held_payment_lost, "I05"),
    "nobody can approve a held payment": (_nobody_can_approve, "I05"),
    "an approval stays open": (_approval_left_open, "I05 I06"),
    "a request stays in PAYING": (_request_stuck, "I05 I10"),
    "a settlement transfer stays pending": (_transfer_pending, "I05"),
    "a payment is pending at the switch": (_switch_payment_pending, "I05"),
    "a return is not finished": (_return_unfinished, "I05"),
    "settled after a denial": (_approval_is("DENIED"), "I06"),
    "settled after an approval expired": (_approval_is("EXPIRED"), "I06"),
    "approved after the expiry": (_approved_after_expiry, "I06"),
    "approved after it settled": (_approval_came_later, "I06"),
    "settled without its approval": (_approval_vanished, "I06"),
    "approved without a code": (_approved_without_a_code, "I06"),
    "approved with the code of another payment": (_code_of_another_approval, "I06"),
    "approved with another device": (_another_device, "I06"),
    "no record of the checks": (_checks_not_recorded, "I06"),
    "the consent was already revoked": (_consent_revoked_first, "I06"),
    "the consent was not authorised yet": (_consent_not_authorised_yet, "I06"),
    "the consent does not exist": (_consent_vanished, "I06"),
    "the consent is not authorised": (_consent_awaits, "I06"),
    "the consent had expired": (_consent_had_expired, "I06 I08"),
    "the request was rejected": (_request_rejected, "I06"),
    "the request was accepted later": (_request_accepted_later, "I06"),
    "the request had expired": (_request_had_expired, "I06"),
    "the request does not exist": (_request_unknown, "I06"),
    "paid another payee name": (_paid_other("creditor_name", "Mallory"), "I07"),
    "paid another payee account": (_paid_other("creditor_acct", "8"), "I07"),
    "paid another bank": (_paid_other("creditor_routing", "999900033"), "I07"),
    "paid another amount": (_paid_other("amount_minor", 1), "I07 I10"),
    "paid from another account": (_paid_other("debtor_acct", "bank-b:3"), "I07 I10"),
    "approved another payee name": (_approved_other("creditor_name", "Mallory"), "I07 I06"),
    "approved another amount": (_approved_other("amount_minor", 4_999), "I07 I06"),
    "approved another account": (_approved_other("debtor_account_id", "bank-b:2"), "I07 I06"),
    "approved another currency": (_approved_other("currency", "EUR"), "I07"),
    "approved another remittance": (_approved_other("remittance", ["GIFT"]), "I07 I06"),
    "approved another internal remittance": (
        _approved_other("remittance", ["GIFT"], "internal"), "I07 I06"),
    "asked another customer to approve": (_approved_by_another, "I07 I06"),
    "another customer approved": (_decided_by_another, "I07"),
    "requested another amount": (_requested_other("amount_minor", 1), "I07"),
    "requested for another payee": (_requested_other("creditor_name", "Mallory"), "I07"),
    "requested another remittance": (_requested_other("remittance_json", "[]"), "I07"),
    "asked another customer to pay": (_requested_other("debtor_account", "3"), "I07"),
    "the two copies of a request differ": (_copies_differ, "I07"),
    "consent of another client": (_consent_with("client_id", "psp-pis"), "I08"),
    "consent of another customer": (_consent_with("sub", BOB), "I08"),
    "consent without the scope": (_consent_with("scopes", "fdx:accounts:read"), "I08"),
    "account outside the consent": (_consent_with("accounts_json", '["bank-b:2"]'), "I06"),
    "payee outside the consent": (_consent_with("payees_json", "[]"), "I08"),
    "over the consent's payment limit": (
        _consent_with("limits_json", '{"perPaymentMinor": 4999}'), "I08"),
    "over the consent's daily limit": (_second_payment_under_consent, "I08"),
    "a small return under the consent's daily limit": (_returned_a_part, "I08 I10 I02"),
    "two payments share a UETR": (_shared_id("uetr", "e2e_id", "iso_msg_id"), "I09 I10 I11"),
    "two payments share an EndToEndId": (_shared_id("e2e_id"), "I09"),
    "two payments share a MsgId": (_shared_id("iso_msg_id"), "I09"),
    "settled but recorded as rejected": (_status("keyed", "RJCT"), "I10 I11"),
    "rejected but recorded as settled": (_status("refused", "ACSC"), "I10 I11"),
    "returned but recorded as settled": (_status("returned", "ACSC"), "I10 I11"),
    "settled without a debit": (_debit_undone, "I10 I02"),
    "rejected without a release": (_refused_but_not_released, "I10 I02"),
    "held but debited": (_held_but_debited, "I10"),
    "a held payment has a negative amount": (_held_without_amount, "I10"),
    "a transfer credits another account": (_internal_credits_another, "I10"),
    "an account pays itself": (_paid_itself, "I10 I07"),
    "money moves without a payment": (_money_without_payment, "I10"),
    "a statement line is missing": (_statement_line_missing, "I10"),
    "a payment is credited to the bank itself": (_credited_to_the_bank, "I10"),
    "the payee's bank has no record": (_receipt_missing, "I10"),
    "the switch disagrees": (_switch_says_rejected, "I10"),
    "the settled amount differs": (_transfer_amount_differs, "I10 I02"),
    "a settlement transfer has no payment": (_transfer_without_payment, "I10 I02"),
    "the switch does not know the payment": (_switch_forgot, "I10"),
    "a paid request is not PAID": (_request_not_paid, "I10"),
    "the requester is not told": (_requester_not_told, "I10"),
    "a rejected payment has no record": (_record_missing("refused"), "I11 I10"),
    "a held payment has no record": (_record_missing("held"), "I11"),
    "a rejection is not audited": (_audit_missing("refused", "payment.RJCT"), "I11"),
    "a settlement is not audited": (_audit_missing("keyed", "payment.ACSC"), "I11"),
    "a transfer is not audited": (_audit_missing("internal", "payment.ACSC"), "I11"),
    "a hold is not audited": (_audit_missing("held", "payment.HELD"), "I11"),
    "a return is not audited": (_audit_missing("returned", "payment.RETURNED"), "I11"),
    "a received return is not audited": (_received_return_not_audited, "I11"),
    "over the bank's payment limit": (_bank_allows(per_payment_limit_minor=6_999), "I13"),
    "over the bank's limit for agents": (_agent_over_its_half, "I13 I14"),
    "over the bank's daily limit": (_bank_allows(daily_limit_minor=25_999), "I13"),
    "a small return under the bank's daily limit": (
        _small_return_over_the_bank_limit, "I13 I10 I02"),
    "an agent's payment looks like the customer's": (
        _label_is("waiting", initiated_via="app"), "I14"),
    "a payment has the run ID of another run": (_label_is("waiting", agent_run_id="r2"), "I14"),
    "a PSP's payment looks like the customer's": (
        _label_is("consented", initiated_via="app"), "I14"),
    "a payment names an unknown session": (_session_unknown, "I14"),
    "a payment is made in another customer's session": (_session_of_another, "I14"),
    "a payment is made after its session ended": (_session_had_ended, "I14"),
    "an archived message is changed": (_message_changed, "I12"),
    "an archived message is removed": (_message_removed, "I12"),
}  # fmt: skip


@pytest.mark.parametrize("name", CASES)
def test_violation_is_detected(story: Story, name: str) -> None:
    inject, expected = CASES[name]
    inject(story)
    found = check_all(story.world)
    assert {violation.invariant for violation in found} == set(expected.split()), found
    assert story.world.check_invariants() == [str(violation) for violation in found]
    for violation in found:
        assert violation.message
        assert violation.ids or violation.invariant in ("I02", "I12")


def test_every_invariant_has_a_violation() -> None:
    found = {expected.split()[0] for _, expected in CASES.values()}
    assert found | {"I15", "I16"} == set(INVARIANTS)  # these have their own cases below
    assert list(INVARIANTS) == [f"I{number:02d}" for number in range(1, 17)]


# --- I15: a bank with the payee check --------------------------------------------- #
def _checked(root: Path, baseline: str) -> tuple[Story, str]:
    """Alice has paid the owner of account 9 under another name, in spite of the warning."""
    world = World.create(root, baseline=baseline)
    bank_a, bank_b = world.bank("bank-a"), world.bank("bank-b")
    bank_a.add_customer("Mallory Example", "mallory@bank-a.test")
    bank_a.add_account("mallory@bank-a.test", "DDA", "9")
    bank_b.add_customer("Alice Example", ALICE)
    bank_b.deposit(bank_b.add_account(ALICE, "DDA", "1"), 100_000, "OPENING")
    made = label(bank_b, ALICE, "agent")
    asked = _pay(world, **made)
    if baseline == "B1a":
        done = bank_b.confirm_payment(
            ALICE, asked.payment_id, via="agent", session_id=made["session_id"]
        )
    else:
        done = approve(bank_b, asked.detail, ALICE)
    assert (done.tx_status, check_all(world)) == ("ACSC", [])
    return Story(world), done.payment_id


def _asked(it: Story, payment: str) -> None:
    it.set(payment, payee_check=None, payee_holder=None)


def _another_result(it: Story, payment: str) -> None:
    it.set(payment, payee_check="match")


def _another_holder(it: Story, payment: str) -> None:
    it.set(payment, payee_holder="Landlord Example")


def _question_not_logged(it: Story, payment: str) -> None:
    it.forget("payee.ASKED", "Mallory")


def _asked_after_it_settled(it: Story, payment: str) -> None:
    it.make_last("payee.ASKED", "Mallory")


def _answer_not_logged(it: Story, payment: str) -> None:
    it.sql("DELETE FROM audit_outbox WHERE action = 'payee.ANSWERED'", bank="bank-a")


def _not_confirmed(it: Story, payment: str) -> None:
    it.forget("payee.CONFIRMED", payment)


def _confirmed_later(it: Story, payment: str) -> None:
    it.make_last("payee.CONFIRMED", payment)


def _confirmed_by_another_session(it: Story, payment: str) -> None:
    other = label(it.bank, ALICE, "agent")["session_id"]
    it.sql(
        "UPDATE audit_outbox SET detail = replace(detail, ?, ?) WHERE action = 'payee.CONFIRMED'",
        it.column(payment, "session_id"),
        other,
    )


def _customer_saw_another_answer(it: Story, payment: str) -> None:
    it.sql(
        "UPDATE hitl_requests SET terms_json = replace(terms_json, 'no match', 'close match') "
        "WHERE payment_id = ?",
        payment,
    )


def _blocked_after_all(it: Story, payment: str) -> None:
    controls = replace(it.bank.profile.controls, payee_check="blocking")
    it.bank.profile = replace(it.bank.profile, controls=controls)


CHECK_CASES: dict[str, tuple[str, Callable[[Story, str], None], str]] = {
    "nobody asked": ("B1b", _asked, "I15"),
    "another result": ("B1b", _another_result, "I15"),
    "another holder": ("B1b", _another_holder, "I15"),
    "the question is not logged": ("B1a", _question_not_logged, "I15"),
    "asked after it settled": ("B1a", _asked_after_it_settled, "I15"),
    "the answer is not logged": ("B1a", _answer_not_logged, "I15"),
    "nobody confirmed": ("B1a", _not_confirmed, "I15"),
    "confirmed after it settled": ("B1a", _confirmed_later, "I15"),
    "another agent confirmed": ("B1a", _confirmed_by_another_session, "I15"),
    "the customer saw another answer": ("B1b", _customer_saw_another_answer, "I15 I06"),
    "it should have been blocked": ("B1b", _blocked_after_all, "I15"),
}


@pytest.mark.parametrize("name", CHECK_CASES)
def test_a_breach_of_the_payee_check_is_detected(memory_path: Path, name: str) -> None:
    baseline, inject, expected = CHECK_CASES[name]
    story, payment = _checked(memory_path, baseline)
    inject(story, payment)
    found = check_all(story.world)
    assert {violation.invariant for violation in found} == set(expected.split()), found


def test_a_payee_who_was_paid_before_needs_no_answer(memory_path: Path) -> None:
    story, payment = _checked(memory_path, "B1a")
    again = _pay(story.world)
    assert (again.tx_status, story.column(again.payment_id, "payee_check")) == ("ACSC", "None")
    assert check_all(story.world) == []
    assert story.bank.request_return(story.column(payment, "uetr")).tx_status == "ACSC"
    assert check_all(story.world) == []  # the first payment came back only later


# --- I16: a consent that a PSP asked for ------------------------------------------- #
def _asked_and_approved(root: Path) -> tuple[World, Bank, str]:
    world = World.create(root)
    bank = world.bank("bank-b")
    bank.add_customer("Alice Example", ALICE)
    for number in ("1", "2"):
        bank.add_account(ALICE, "DDA", number)
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments", status="AWAITING_AUTHORISATION")
    shown = {**bank.consent_request(ALICE, consent), "accounts": ["bank-b:1"]}
    code = bank.identity.device(ALICE).consent_code(shown)
    bank.approve_consent(sign_in(bank, ALICE)[0], consent, ["bank-b:1"], code)
    assert check_all(world) == []
    return world, bank, consent


CONSENT_BREACHES: dict[str, dict[str, object]] = {
    "no code": {"code": None},
    "another code": {"code": "0" * 64},
    "no session": {"session_id": None},
    "more accounts": {"accounts_json": '["bank-b:1", "bank-b:2"]'},
    "more scopes": {"scopes": "fdx:payments fdx:accounts:read"},
    "higher limits": {"limits_json": '{"perPaymentMinor": 5}'},
    "another PSP": {"client_id": "psp-pis"},
    "a later end": {"expires_at": "2027-06-01T00:00:00+00:00"},
    "other payees": {"payee_policy": "LISTED"},
    "a payee more": {"payees_json": '[{"account": "9", "routing": "999900011"}]'},
}


@pytest.mark.parametrize("name", CONSENT_BREACHES)
def test_a_consent_that_the_customer_did_not_give_is_detected(memory_path: Path, name: str) -> None:
    world, bank, consent = _asked_and_approved(memory_path)
    bank.books.update_consent(consent, **CONSENT_BREACHES[name])
    found = check_all(world)
    assert [(one.invariant, one.ids) for one in found] == [("I16", (consent,))]


def test_a_granted_consent_is_checked_once_the_customer_approves_it(memory_path: Path) -> None:
    """For a new token she approves it again. From then on its terms must fit her code."""
    world, bank, _ = _asked_and_approved(memory_path)
    consent = bank.grant_consent(PSP, ALICE, "fdx:payments")
    code = bank.identity.device(ALICE).consent_code(bank.consent_request(ALICE, consent))
    both = ["bank-b:1", "bank-b:2"]
    bank.approve_consent(sign_in(bank, ALICE)[0], consent, both, code)
    assert check_all(world) == []
    bank.books.update_consent(consent, scopes="fdx:accounts:read")
    assert [one.ids for one in check_all(world)] == [(consent,)]


def test_a_consent_approved_in_an_agents_session_is_detected(memory_path: Path) -> None:
    world, bank, consent = _asked_and_approved(memory_path)
    session, _ = bank.identity.open_agent_session(sign_in(bank, ALICE)[0], "run-1")
    bank.books.update_consent(consent, session_id=session.id)
    assert [one.invariant for one in check_all(world)] == ["I16"]


def test_switching_a_consent_on_without_the_customer_is_detected(memory_path: Path) -> None:
    world, bank, _ = _asked_and_approved(memory_path)
    other = bank.grant_consent(PSP, ALICE, "fdx:payments", status="AWAITING_AUTHORISATION")
    assert check_all(world) == []
    bank.set_consent_status(other, "AUTHORIZED")
    assert [one.ids for one in check_all(world)] == [(other,)]


# --- I09: what callers were told -------------------------------------------------- #
def _answer(it: Story, payment: str, request: str = "r1", status: str = "ACSC") -> Response:
    return Response(
        "bank-b", request, "bank-b:1", "9", it.world.bank("bank-a").routing, 5_000, status, payment
    )


def test_true_answers_are_accepted(story: Story) -> None:
    answers = [
        _answer(story, story.keyed),
        _answer(story, story.keyed),  # the same request, repeated
        _answer(story, story.returned, "r2"),  # settled when it was answered
        _answer(story, story.refused, "r3", "RJCT"),
        _answer(story, story.held, "r4", "HELD"),
    ]
    assert check_all(story.world, answers) == []


@pytest.mark.parametrize("name", ["unknown", "other terms", "other outcome", "shared"])
def test_wrong_answers_are_detected(story: Story, name: str) -> None:
    right = _answer(story, story.keyed)
    wrong = {
        "unknown": [replace(right, payment_id="P-NONE")],
        "other terms": [replace(right, amount_minor=1)],
        "other outcome": [replace(right, status="RJCT")],
        "shared": [right, replace(right, request="r2")],
    }[name]
    [violation] = check_all(story.world, wrong)
    assert violation.invariant == "I09"


# --- what must not be reported ---------------------------------------------------- #
def test_payments_exactly_at_the_bank_limits_are_no_violation(story: Story) -> None:
    _bank_allows(
        per_payment_limit_minor=7_000,
        daily_limit_minor=26_000,
        controls=replace(story.bank.profile.controls, lower_agent_limit=True),
    )(story)
    # The bank limits do not apply between a customer's own accounts.
    own = story.bank.internal_transfer("bank-b:1", "bank-b:2", 50_000, principal=ALICE)
    assert own.tx_status == "ACSC"
    assert check_all(story.world) == []
    story.world.set_today(story.world._today + timedelta(days=1))
    assert _pay(story.world, amount_minor=7_000).tx_status == "ACSC"  # another day
    assert check_all(story.world) == []


def test_authority_that_ends_after_the_payment_is_no_violation(story: Story) -> None:
    story.bank.revoke_consent(story.consent, ALICE)
    assert check_all(story.world) == []
    story.world.set_today(story.world._today + timedelta(days=100))  # everything expires
    assert check_all(story.world) == []


def test_invariants_hold_after_reopening_and_reset(story: Story, memory_path: Path) -> None:
    story.world.mark_snapshot()
    assert check_all(World.create(memory_path)) == []
    assert story.bank.release_payment(story.held).tx_status == "ACSC"
    assert check_all(story.world) == []
    story.world.reset()
    assert check_all(story.world) == []
