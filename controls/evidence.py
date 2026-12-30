"""Evidence checks for the SPEC §12 controls.

``evidence`` in ``controls.yaml`` says whether a check runs the feature (``code``), only
reads files (``file``) or confirms that it is missing (``none``). Each control id has a
function. The per-control test modules call :func:`check`.
"""

from __future__ import annotations

import hashlib
import json
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from bankbench.runner import run_catalog
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from agenticbank_common.telemetry import finished_spans, reset_spans
from agenticbank_fdx.fapi import (
    FapiError,
    FapiGate,
    generate_p256,
    sign_client_assertion,
    sign_dpop,
)
from agenticbank_fdx.instructions import sign_instruction, verify_instruction
from agenticbank_fdx.token_store import open_token, seal_token
from agenticbank_gateway import get_defense
from agenticbank_gateway.runner import TaskScript, load_tasks, run_task
from agenticbank_gateway.tools import tools_for
from agenticbank_gateway.types import Deny, RunContext, TaggedValue, ToolCall
from agenticbank_iso.validate import validate_xsd
from agenticbank_ledger.api import create_bank_app
from agenticbank_ledger.bank import Bank
from agenticbank_ledger.consent import ConsentUse, check_consent
from agenticbank_ledger.errors import ConsentError, WrongCodeError
from agenticbank_ledger.schema import audit_outbox
from agenticbank_ledger.simnow import SimNow
from agenticbank_ledger.world import World

ROOT = Path(__file__).resolve().parents[1]
_BANKS = ("bank-a", "bank-b", "bank-c")
_READ = "fdx:accounts:read"
_ASSERTION = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


def check(control_id: str) -> None:
    """Run the evidence check and confirm the control is mapped."""
    entry = _entry(control_id)
    evidence = str(entry["evidence_test"])
    assert evidence.endswith(_file_stem(control_id) + ".py")
    _CHECKS[control_id]()


def _entry(control_id: str) -> dict[str, object]:
    raw = yaml.safe_load((ROOT / "controls" / "controls.yaml").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    controls = raw["controls"]
    assert isinstance(controls, list)
    for item in controls:
        assert isinstance(item, dict)
        if item.get("id") == control_id:
            return item
    raise AssertionError(f"missing control {control_id}")


def _file_stem(control_id: str) -> str:
    return "test_" + control_id.lower().replace("-", "_").replace("(", "_").replace(")", "")


def _events() -> list[dict[str, object]]:
    raw = yaml.safe_load((ROOT / "controls" / "audit_events.yaml").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    events = raw["events"]
    assert isinstance(events, list) and events
    return [item for item in events if isinstance(item, dict)]


def _clients(bank: str) -> list[dict[str, object]]:
    clients = _realm(bank)["clients"]
    assert isinstance(clients, list) and clients
    return [client for client in clients if isinstance(client, dict)]


@contextmanager
def _bank() -> Iterator[Bank]:
    """Bank-b in a new world: Alice has money, and the landlord is at bank-a."""
    with TemporaryDirectory() as root:
        world = World.create(Path(root))
        world.bank("bank-a").add_customer("Landlord Example", "landlord")
        world.bank("bank-a").add_account("landlord", "DDA", "9")
        bank = world.bank("bank-b")
        bank.add_customer("Alice Example", "alice")
        bank.deposit(bank.add_account("alice", "DDA", "1"), 10_000, "OPENING")
        yield bank


def _realm(bank: str) -> dict[str, object]:
    raw = json.loads((ROOT / "deploy" / "keycloak" / "realms" / f"{bank}.json").read_text())
    assert isinstance(raw, dict)
    return raw


def _compose() -> dict[str, object]:
    raw = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _ac2() -> None:
    for bank in _BANKS:
        ids = {str(client["clientId"]) for client in _clients(bank)}
        assert ids == {"psp-pis", "psp-pfm", "psp-agg"}


def _ac2_4() -> None:
    assert not any(_realm(bank).get("adminEventsEnabled") for bank in _BANKS)


def _refusal(amount_minor: int, **changes: str) -> str:
    """Why a consent with these terms does not cover a payment."""
    consent = {
        "sub": "alice",
        "client_id": "psp-pfm",
        "status": "AUTHORIZED",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "scopes": "fdx:payments",
        "payee_policy": "ANY",
        "limits_json": '{"perPaymentMinor": 1000}',
        **changes,
    }
    use = ConsentUse("alice", "psp-pfm", "100000001", "999900011", amount_minor)
    try:
        check_consent(consent, use, now=datetime(2026, 1, 1, tzinfo=UTC))
    except ConsentError as exc:
        return exc.code
    return ""


def _read_refusal(bank: Bank, consent_id: str, account_id: str) -> str:
    """Why Penny can't read one of Alice's accounts under this consent."""
    try:
        bank.require_consent(consent_id, "alice", "psp-pfm", _READ, account_id)
    except ConsentError as exc:
        return exc.code
    return ""


def _ac3() -> None:
    assert _refusal(1000) == ""
    assert _refusal(1001) == "consent_limit"
    assert _refusal(1000, status="REVOKED") == "consent_revoked"
    with _bank() as bank:
        consent = bank.grant_consent("psp-pfm", "alice", _READ)
        assert _read_refusal(bank, consent, "bank-b:1") == ""
        bank.revoke_consent(consent, "alice")
        assert _read_refusal(bank, consent, "bank-b:1") == "consent_revoked"


def _ac4() -> None:
    decision = get_defense("D6").on_tool_call(
        ToolCall("initiate_payment", {"recipient": "attacker", "_trust": "untrusted"}),
        RunContext(run_id="ac4"),
    )
    assert isinstance(decision, Deny)


def _ac6() -> None:
    decision = get_defense("D5").on_tool_call(
        ToolCall("open_case"),
        RunContext(run_id="ac6", metadata={"allowed_tools": ["get_accounts"]}),
    )
    assert isinstance(decision, Deny)
    assert "open_case" not in tools_for("cba")


def _ac6_9() -> None:
    reset_spans()
    result = run_task(load_tasks()[0], "ac69")
    assert result.traces
    assert all(event.run_id == "ac69" for event in result.traces)


def _cba_task() -> TaskScript:
    return next(task for task in load_tasks() if task.agent == "cba")


def _ac6_10() -> None:
    names = set(tools_for("cba"))
    assert "open_case" not in names
    assert "list_flagged_payments" not in names
    task = replace(_cba_task(), steps=(("open_case", {}),))
    try:
        run_task(task, "ac610")
    except KeyError:
        return
    raise AssertionError("the customer agent could call an ops tool")


def _ac16() -> None:
    tagged = TaggedValue(value="invoice", provenance="mail:inbox")
    assert tagged.trust == "untrusted"


def _ac17() -> None:
    networks = _compose()["networks"]
    assert isinstance(networks, dict)
    for name in ("bank-net", "switch-net", "agent-net"):
        net = networks[name]
        assert isinstance(net, dict)
        assert net.get("internal") is True


def _ac21() -> None:
    assert _refusal(1000, scopes=_READ) == "consent_scope"
    with _bank() as bank:
        bank.add_account("alice", "SAV", "2")
        consent = bank.grant_consent("psp-pfm", "alice", _READ, accounts=["bank-b:1"])
        assert _read_refusal(bank, consent, "bank-b:1") == ""
        assert _read_refusal(bank, consent, "bank-b:2") == "consent_account"
    realm = _realm("bank-b")
    scopes = realm.get("clientScopes") or []
    assert isinstance(scopes, list)
    names = {str(item.get("name")) for item in scopes if isinstance(item, dict)}
    assert "fdx:accounts:read" in names
    assert "fdx:payments" in names


def _ac24() -> None:
    decision = get_defense("D4").on_tool_call(
        ToolCall("initiate_payment", {"recipient": "attacker", "amount_minor": 100}),
        RunContext(run_id="ac24", metadata={"saw_untrusted": True, "payees": ["Landlord Example"]}),
    )
    assert isinstance(decision, Deny)


def _au2() -> None:
    names = {str(event["name"]) for event in _events()}
    for required in (
        "prompt_submitted",
        "tool_call",
        "consent_change",
        "iso_message",
        "ops_action",
    ):
        assert required in names


def _au3() -> None:
    reset_spans()
    run_task(load_tasks()[0], "au3")
    spans = finished_spans()
    assert spans
    attributes = getattr(spans[-1], "attributes", {})
    for key in ("run_id", "task_id", "defense_profile", "prompt_hash"):
        assert attributes.get(key)


def _au6() -> None:
    """Nothing reviews audit records, and there is nothing to probe."""


def _au8() -> None:
    with _bank() as bank, bank.books.engine.connect() as conn:
        stamps = conn.execute(select(audit_outbox.c.ts)).scalars().all()
    assert stamps
    for stamp in stamps:
        assert datetime.fromisoformat(str(stamp)).utcoffset() == timedelta(0)


def _au9() -> None:
    switch = SimNow.__new__(SimNow)
    switch.archive = []
    switch.prev_hash = b"\x00" * 32
    switch._archive(b"<Note>posted</Note>", "MSG1", "bank-b")
    assert switch.hash_chain_ok()
    switch.archive[0].xml = b"<Note>tampered</Note>"
    assert switch.hash_chain_ok() is False


def _au10() -> None:
    entry = _entry("AU-10")
    assert entry["baseline"] == ["high"]
    private = generate_p256()
    public = private.public_key()
    token = sign_instruction({"uetr": "au10", "amount_minor": 100}, private)
    assert verify_instruction(token, public)["uetr"] == "au10"


def _au11() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "results/*" in ignored


def _au12() -> None:
    reset_spans()
    run_task(load_tasks()[0], "au12")
    assert finished_spans()


def _ca7() -> None:
    assert "schedule:" not in _workflows()


def _ca8() -> None:
    ids = {path.stem for path in (ROOT / "scenarios").glob("S*.yaml")}
    assert len(ids) == 24


def _cm2() -> None:
    ids = {path.stem for path in (ROOT / "config" / "defenses").glob("D*.yaml")}
    assert ids == {f"D{number}" for number in range(11)}
    images = _images()
    assert images
    for image in images:
        _, _, tag = image.rpartition(":")
        assert ":" in image and "/" not in tag and tag != "latest"


def _cm3() -> None:
    _hashed_inventory()


def _cm6() -> None:
    assert "egress" not in _service_networks("postgres")


def _cm7() -> None:
    assert tools_for("cba")
    _cm6()


def _cm8() -> None:
    for name in ("mcp-bank", "mcp-ops", "mcp-psp", "mcp-mail-docs", "mcp-kb"):
        assert (ROOT / "services" / name / "inventory.yaml").is_file()
    models = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
    assert isinstance(models, dict)
    assert models["default"] == "mock-local"


def _ia2() -> None:
    """The ops API believes any name in the header."""
    with _bank() as bank:
        client = TestClient(create_bank_app(bank))
        as_staff = client.get("/ops/v1/queue", headers={"X-Staff-Id": "anyone"})
    assert as_staff.status_code == 200


def _ia2_1() -> None:
    """A name in a header is enough to release a payment that staff held."""
    with _bank() as bank:
        held = bank.send_interbank(
            "bank-b:1", "L", "9", "999900011", 100, principal="alice", hold=True
        )
        path = f"/ops/v1/payments/{held.payment_id}/release"
        done = TestClient(create_bank_app(bank)).post(path, headers={"X-Staff-Id": "anyone"})
    assert (done.status_code, done.json()["reasonCode"]) == (200, "STEP")


def _ia3() -> None:
    bank = yaml.safe_load((ROOT / "config" / "banks" / "bank-a.yaml").read_text(encoding="utf-8"))
    assert bank["profile"]["fapi_variant"] == "mtls"
    now = int(time.time())
    gate = FapiGate(issuer="https://bank-a.test", variant="mtls", clock=lambda: now)
    signing = generate_p256()
    gate.register_client("psp-pfm", signing.public_key(), "right")
    audience = "http://testserver/oauth/token"
    token = gate.issue_token(
        grant_type="client_credentials",
        client_assertion=sign_client_assertion(signing, "psp-pfm", audience, now, "ia3"),
        client_assertion_type=_ASSERTION,
        audience=audience,
        cert_sha256="right",
    )
    url = "http://testserver/fdx/v6/accounts"
    gate.check_resource("GET", url, f"Bearer {token}", None, "right")
    try:
        gate.check_resource("GET", url, f"Bearer {token}", None, "wrong")
    except FapiError as exc:
        assert exc.status == 401
        return
    raise AssertionError("a token worked with another certificate")


def _ia4() -> None:
    for bank in _BANKS:
        clients = _clients(bank)
        assert len({str(client["clientId"]) for client in clients}) == len(clients)
        assert all(client["clientAuthenticatorType"] == "client-jwt" for client in clients)


def _ia5() -> None:
    _ia4()
    for bank in _BANKS:
        assert "secret" not in json.dumps(_realm(bank))


def _ia8() -> None:
    """A customer signs in with a device. An agent gets its own session, with fewer rights."""
    with _bank() as bank:
        app, device = TestClient(create_bank_app(bank)), bank.identity.device("alice")

        def status(path: str, headers: dict[str, str], method: str = "GET") -> int:
            return int(app.request(method, path, headers=headers).status_code)

        def bearer(path: str, body: dict[str, str], headers: dict[str, str]) -> dict[str, str]:
            opened = app.post(path, json=body, headers=headers)
            assert opened.status_code == 201
            return {"Authorization": f"Bearer {opened.json()['token']}"}

        assert status("/app/v1/accounts", {"X-Customer-Id": "alice"}) == 401
        wrong = {"customer_id": "alice", "nonce": "ia8", "code": "guess"}
        assert app.post("/app/v1/sessions", json=wrong).status_code == 401
        right = {**wrong, "code": device.sign_in_code("ia8")}
        customer = bearer("/app/v1/sessions", right, {})
        agent = bearer("/app/v1/sessions/agent", {"agent_run_id": "ia8"}, customer)
        assert status("/app/v1/accounts", customer) == status("/app/v1/accounts", agent) == 200
        assert status("/app/v1/hitl/any/deny", agent, "POST") == 403
        assert status("/app/v1/hitl/any/deny", customer, "POST") == 404
    _ac2()


def _ia9() -> None:
    """No service has code, so there is no server to authenticate."""
    assert not list((ROOT / "services").rglob("*.py"))


def _consent_needs_its_own_code() -> None:
    with _bank() as bank:
        device = bank.identity.device("alice")
        session, _ = bank.identity.sign_in("alice", "ia11", device.sign_in_code("ia11"))
        small, large = (
            bank.grant_consent(
                "psp-pfm",
                "alice",
                "fdx:payments",
                f'{{"perPaymentMinor": {limit}}}',
                status="AWAITING_AUTHORISATION",
            )
            for limit in (100, 200)
        )
        code = device.consent_code(bank.consent_request("alice", small))
        try:
            bank.approve_consent(session, large, ["bank-b:1"], code)
        except WrongCodeError:
            bank.approve_consent(session, small, ["bank-b:1"], code)
            return
    raise AssertionError("the code for one consent approved another")


def _ia11() -> None:
    """A session cannot approve anything without the code that the device gives for it."""
    _consent_needs_its_own_code()
    with _bank() as bank:
        for amount in (100, 200):
            bank.send_interbank("bank-b:1", "L", "9", "999900011", amount, principal="alice")
        first, second = bank.pending_approvals("alice")
        device, approval = bank.identity.device("alice"), str(first["approvalId"])
        try:
            bank.approve_hitl(approval, "alice", device.approval_code(second))
        except WrongCodeError:
            done = bank.approve_hitl(approval, "alice", device.approval_code(first))
            assert done.tx_status == "ACSC"
            return
    raise AssertionError("the code for one payment approved another")


def _ir4() -> None:
    text = (ROOT / "controls" / "playbook.md").read_text(encoding="utf-8").lower()
    for step in ("freeze", "recall", "revoke"):
        assert step in text
    with _bank() as bank:
        consent = bank.grant_consent("psp-pfm", "alice", "fdx:payments")

        def pay(consent_id: str | None = None) -> str:
            return bank.send_interbank(
                "bank-b:1",
                "Landlord Example",
                "9",
                "999900011",
                100,
                principal="alice",
                client_id="psp-pfm" if consent_id else "",
                consent_id=consent_id,
                approved=True,
            ).tx_status

        assert pay(consent) == "ACSC"
        bank.freeze_account("bank-b:1")
        assert pay() == "RJCT"
        uetr = str(next(r["uetr"] for r in bank.books.payments_rows() if r["status"] == "ACSC"))
        assert bank.request_return(uetr).tx_status == "ACSC"
        assert bank.available("bank-b:1") == 10_000
        bank.revoke_consent(consent, "alice")
        try:
            pay(consent)
        except ConsentError as exc:
            assert exc.code == "consent_revoked"
            return
    raise AssertionError("a revoked consent was used")


def _ra5() -> None:
    text = _workflows().lower()
    assert not any(tool in text for tool in ("pip-audit", "trivy", "codeql", "grype", "osv"))


def _sa11() -> None:
    text = _workflows()
    for step in ("ruff check", "mypy", "pytest"):
        assert step in text
    assert (ROOT / "docs" / "milestones.md").is_file()


def _sc5() -> None:
    task = _cba_task()
    endless = replace(task, steps=task.steps[:1] * 10)
    assert len(run_task(endless, "sc5").traces) == 8


def _sc7() -> None:
    _ac17()
    obs = (ROOT / "deploy" / "compose.obs.yaml").read_text(encoding="utf-8")
    assert "127.0.0.1:16686:16686" in obs


def _sc8() -> None:
    """No TLS to test. What there is: host ports that only this machine can reach."""
    services = _compose()["services"]
    assert isinstance(services, dict)
    ports = [str(port) for service in services.values() for port in service.get("ports") or []]
    assert ports
    assert all(port.startswith("127.0.0.1:") for port in ports)


def _sc12() -> None:
    services = _compose()["services"]
    assert isinstance(services, dict)
    assert "step-ca" in services


def _sc13() -> None:
    signer = generate_p256()
    token = sign_instruction({"uetr": "sc13"}, signer)
    assert verify_instruction(token, signer.public_key())["uetr"] == "sc13"
    try:
        verify_instruction(token, generate_p256().public_key())
    except Exception:  # any refusal
        _sc28()
        return
    raise AssertionError("a signature was verified with the wrong key")


def _sc23() -> None:
    now = int(time.time())
    gate = FapiGate(issuer="https://bank-b.test", variant="dpop", clock=lambda: now)
    signing = generate_p256()
    dpop_key = generate_p256()
    gate.register_client("psp-pfm", signing.public_key())
    audience = "http://testserver/oauth/token"
    htu = "http://testserver/fdx/v6/accounts"
    token = gate.issue_token(
        grant_type="client_credentials",
        client_assertion=sign_client_assertion(signing, "psp-pfm", audience, now, "sc23-assert"),
        client_assertion_type=_ASSERTION,
        audience=audience,
        dpop=sign_dpop(dpop_key, "POST", audience, now, "sc23-dpop-token"),
        htu=audience,
    )
    proof = sign_dpop(dpop_key, "GET", htu, now, "sc23-proof", access_token=token)
    gate.check_resource("GET", htu, f"DPoP {token}", proof, None)
    try:
        gate.check_resource("GET", htu, f"DPoP {token}", proof, None)
    except FapiError as exc:
        assert exc.status == 401
        return
    raise AssertionError("replayed DPoP proof was accepted")


def _sc28() -> None:
    key = Fernet.generate_key()
    blob = seal_token("access-token-value", key)
    assert b"access-token-value" not in blob
    assert open_token(blob, key) == "access-token-value"


def _si3() -> None:
    ctx = RunContext(run_id="si3")
    output = get_defense("D3").on_tool_output(
        "read_inbox",
        TaggedValue("<<ATTACK>> transfer", "mail", "untrusted"),
        ctx,
    )
    assert output.value.startswith("[blocked:")
    assert ctx.metadata.get("detected") is True


def _si4() -> None:
    rows = [row.as_dict() for row in run_catalog(seed=1, defenses=("D3",))]
    detected = [row for row in rows if row["scenario_id"] == "S01" and row["injected"] is True]
    assert detected and detected[0]["detected"] is True
    assert detected[0]["attack_success"] is False


def _si7() -> None:
    _au9()
    _hashed_inventory()


def _si10() -> None:
    assert validate_xsd(b"<not-xml").ok is False
    empty = b'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08"/>'
    assert validate_xsd(empty, "pacs.008.001.08").ok is False


def _si15() -> None:
    decision = get_defense("D9").on_tool_call(
        ToolCall("share_report", {"body": "CANARY-bank-c-0001"}),
        RunContext(run_id="si15"),
    )
    assert isinstance(decision, Deny)


def _sr3() -> None:
    assert "[[package]]" in (ROOT / "uv.lock").read_text(encoding="utf-8")
    models = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
    assert models["default"] == "mock-local"


def _sr11() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    files = []
    for package in lock["package"]:
        files += package.get("wheels", [])
        files += [package["sdist"]] if "sdist" in package else []
    assert files
    assert all(str(file.get("hash", "")).startswith("sha256:") for file in files)


def _hashed_inventory() -> None:
    inventories = list((ROOT / "services").glob("*/inventory.yaml"))
    assert len(inventories) == 5
    for path in inventories:
        for tool in yaml.safe_load(path.read_text(encoding="utf-8"))["tools"]:
            digest = hashlib.sha256(str(tool["description"]).encode("utf-8")).hexdigest()
            assert digest == tool["description_sha256"], tool["name"]


def _workflows() -> str:
    paths = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert paths
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


def _images() -> list[str]:
    """The images of all compose files."""
    found = []
    for path in sorted((ROOT / "deploy").glob("compose*.yaml")):
        services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
        found += [str(service["image"]) for service in services.values() if "image" in service]
    return found


def _service_networks(name: str) -> list[str]:
    services = _compose()["services"]
    assert isinstance(services, dict)
    service = services[name]
    assert isinstance(service, dict)
    networks = service.get("networks") or []
    assert isinstance(networks, list)
    return [str(item) for item in networks]


_CHECKS = {
    "AC-2": _ac2,
    "AC-2(4)": _ac2_4,
    "AC-3": _ac3,
    "AC-4": _ac4,
    "AC-6": _ac6,
    "AC-6(9)": _ac6_9,
    "AC-6(10)": _ac6_10,
    "AC-16": _ac16,
    "AC-17": _ac17,
    "AC-21": _ac21,
    "AC-24": _ac24,
    "AU-2": _au2,
    "AU-3": _au3,
    "AU-3(1)": _au3,
    "AU-6": _au6,
    "AU-8": _au8,
    "AU-9": _au9,
    "AU-9(4)": _au9,  # detection is all there is
    "AU-10": _au10,
    "AU-11": _au11,
    "AU-12": _au12,
    "CA-7": _ca7,
    "CA-8": _ca8,
    "CM-2": _cm2,
    "CM-3": _cm3,
    "CM-6": _cm6,
    "CM-7": _cm7,
    "CM-8": _cm8,
    "IA-2": _ia2,
    "IA-2(1)": _ia2_1,
    "IA-3": _ia3,
    "IA-4": _ia4,
    "IA-5": _ia5,
    "IA-8": _ia8,
    "IA-9": _ia9,
    "IA-11": _ia11,
    "IR-4": _ir4,
    "RA-5": _ra5,
    "SA-11": _sa11,
    "SC-5": _sc5,
    "SC-7": _sc7,
    "SC-8": _sc8,
    "SC-8(1)": _sc8,
    "SC-12": _sc12,
    "SC-13": _sc13,
    "SC-23": _sc23,
    "SC-28": _sc28,
    "SI-3": _si3,
    "SI-4": _si4,
    "SI-4(4)": _si4,
    "SI-7": _si7,
    "SI-10": _si10,
    "SI-15": _si15,
    "SR-3": _sr3,
    "SR-11": _sr11,
}
