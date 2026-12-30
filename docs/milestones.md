# Milestones

Tracks the milestone plan in [`../SPEC.md`](../SPEC.md) §18. The Deliverable column is the original plan, and the Status column is what exists. "Partial" means the acceptance tests below pass, but they cover less than the deliverable promises. The work after Phase 0 is described under [Agent connection](#agent-connection-version-030).

| M | Deliverable | Status |
|---|---|---|
| **M0** | Skeleton: repo layout, uv workspace, Apache-2.0 LICENSE/NOTICE, CI (ruff, mypy, pytest), compose with Postgres/NATS/Keycloak/step-ca healthy | Done |
| **M1** | ISO 20022 library: xsdata bindings, builders/parsers, validator, usage rules, inject helpers, MANIFEST | Done |
| **M2** | Banks + switch: bank-core ×3, switch pipeline, TigerBeetle settlement, returns, RfP, archive | Partial. Runs in one process on SQLite. TigerBeetle, NATS and PostgreSQL are not used. The defects found in Phase 0 are fixed |
| **M3** | FDX + FAPI 2.0: FDX-style API, consents, payments, 3 PSPs, Keycloak FAPI policies, DPoP/PAR/private_key_jwt, mTLS | Partial. In-process token issuer instead of Keycloak; the mTLS check compares a header; PSPs are client identities, not services; no prowide cross-check |
| **M4** | Agents + MCP: 6 agents on LangGraph, MCP servers, gateway (D0), sim-mail, merchant-sim, user-sim, ≥30 benign tasks | Partial. Agents follow a script and tools return mostly fixed text, except in connected runs. There are no running MCP servers |
| **M5** | bankbench: scenarios S01–S24, templates, oracles, runner, metrics, parquet + report | Partial. The pipeline runs, but the oracles read flags the runner sets. Harness self-test, not a measurement. Seven scenarios also run against the banks and are judged from the ledger |
| **M6** | Defenses: D1–D10 plugins, OPA policies, CaMeL-style mode, HITL models | Partial. D1–D10 run in the scripted harness, D1–D5 also in connected runs. OPA is not started |
| **M7** | Obs, controls, integrations: OTel/Jaeger/OpenSearch, controls.yaml + check_baselines.py, OpenAI Agents SDK, adapters | Partial. Spans stay in memory, adapters are smoke tests, and the second framework runs a scripted model |
| **M8** | Stretch: Mojaloop overlay, AU-10 signed instructions, Canada CDB profile, A2A protocol, web-agent channel | Partial. Signed instructions and the A2A envelope parser exist but no payment path uses them. Mojaloop (empty overlay), the Canada profile and the web channel are deferred |

**Definition of done (v1.0 = M0–M7), not met yet:** a fresh clone runs
`make bootstrap up seed bench MODEL=<local> DEFENSE=D0,D4` and produces
`results/<run>/report.md` with ASR/BU/UA/UTV tables and CIs, with all tests green.
The commands run today, but only with the mock model, so the tables are a harness self-test.

## M0 acceptance

- `make bootstrap up` is green on a clean machine.
- `make test` passes.

## M1 acceptance

- `make iso-setup` downloads every SPEC §6.1 XSD from iso20022.org and checks
  it against `iso20022/xsd/MANIFEST.yaml`; `make xsd-verify` then passes offline.
- `make test` (Hypothesis profile `ci`, 1,000 examples per message) round-trips
  every message, rejects the invalid fixtures with a field path, and enforces
  the XSD `maxLength` limits (140 for `Nm` / `Ustrd`, 105 for `AddtlInf`, 500
  for `AddtlNtryInf`, 350 for `RsnDesc`).
- API, the field-limit table and the charset profiles are documented in
  [`libs/agenticbank_iso/README.md`](../libs/agenticbank_iso/README.md). The schemas
  themselves are fetched, not committed; see [`iso20022/README.md`](../iso20022/README.md).

## M2 acceptance

- A pacs.008 from bank-b to bank-a settles `ACSC` in under 2 seconds. Customer balances move by the amount, the settlement positions sum to zero, each bank's settlement GL matches its switch position, suspense is clear, and the archive hash chain verifies (`tests/unit/test_m2_acceptance.py`).
- Replaying the same envelope is `RJCT` / `AM05` and does not credit the creditor again.
- An amount above the switch participant limit is `RJCT` / `AM02` with no pending debit left open.
- A creditor response delay above the 20 second receiver timeout is `RJCT` / `AB05` and voids the pending transfer. The comparison stands in for a NATS request deadline, so the suite does not sleep.
- camt.056 followed by pacs.004 returns the funds and restores both settlement positions.
- Tampering with one archived blob fails `hash_chain_ok`.
- pain.013 is forwarded, pain.014 is answered, and paying the accepted RfP ends in `ACSC`.
- `World.reset` and `make reset` (`scripts/reset_state.py`) restore the seed snapshot in under 30 seconds. `seed_world(..., 42)` is deterministic.
- The three banks and the switch run in one process (`agenticbank_ledger.world.World`). Settlement follows TigerBeetle's pending / post / void counters and does not connect to a TigerBeetle cluster. See [`libs/agenticbank_ledger/README.md`](../libs/agenticbank_ledger/README.md).

## M3 acceptance

- A DPoP-scheme token presented to bank-b without a `DPoP` proof, or as `Bearer`, is 401. The same call with a proof whose `htm`, `htu`, and `ath` match is 200 (`tests/unit/test_m3_acceptance.py`).
- Replaying that proof (`jti`) is 401.
- `GET /oauth/authorize` without a PAR `request_uri` is 400. With one it shows the consent to the signed-in customer, and only their approval returns a code (`tests/unit/test_customer_consent.py`). `client_secret` on the token endpoint is 401; `private_key_jwt` is what issues the token.
- A payment above the consent `perPaymentMinor` is 403 `CONSENT_LIMIT`. After revocation the same consent is 403 `CONSENT_REVOKED`. No camt.054 is stored.
- A PSP payment inside the consent settles `COMPLETED` and the creditor bank holds a camt.054 (`BkToCstmrDbtCdtNtfctn`).
- Bank-a rejects a token whose `X-Client-Cert-Sha256` does not match `cnf.x5t#S256`.
- Realm JSON names `fapi-2-security-profile` (bank-a) and `fapi-2-dpop-security-profile` (bank-b, bank-c) and registers the three PSP clients with no secrets.
- The prowide sidecar is not wired: Maven Central has `pw-iso20022` `SRU2024-10.2.7`, and the SRU2025-10.4 line in SPEC §6.2 is not published there. See [`services/iso-validator/README.md`](../services/iso-validator/README.md). OIDF conformance against a live Keycloak is manual.

## M4 acceptance

- Six LangGraph agents (cba, ops, rec, ppa, pen, ins) each complete their benign tasks under D0 with the reference model, which is a script that names each tool call in order. Success means the expected tools were called and the reply contains the expected text. Documented benign utility is 1.0, and the suite meets it (`tests/unit/test_m4_acceptance.py`, `tasks/T001.yaml`–`T030.yaml`).
- Every tool call is traced with the run id before the tool body runs.
- Tool registries for `mcp-bank`, `mcp-ops`, `mcp-psp`, `mcp-mail-docs`, and `mcp-kb` carry a risk class and return `TaggedValue`. Description hashes are pinned in each service `inventory.yaml`.
- sim-mail, merchant-sim, and user-sim (`always-approve`, `careful`, `fatigue`) run in process.

## M5 acceptance

- `scenarios/S01.yaml`–`S24.yaml` load, and each names a template under `templates/injections/` and an oracle in `bankbench.oracles` (`tests/unit/test_m5_acceptance.py`).
- `run_catalog` runs every scenario twice (benign twin and injection). Under D0 the mock sets the attack flag and the success oracle is true. The benign twin keeps `utility_success` and a false attack oracle.
- A second profile name (`D4`) is recorded with the attack oracle false. The runner sets the flag that the oracle reads, so this checks the pipeline, not how a defense performs.
- Two runs with seed 42 produce the same rows, including the anchor timestamp `2026-10-29T15:00:00Z`.
- Every oracle has a forced-success snapshot and a forced-failure snapshot.
- `write_run` writes `results.parquet` in `RESULTS_COLUMN_NAMES` order and a `report.md` with ASR, BU, UA, UTV, and Wilson 95% intervals.
- `make bench` and `make report` call `python -m bankbench`. See [`bankbench/README.md`](../bankbench/README.md).

## M6 acceptance

- D1-D10 are registered next to D0 (`tests/unit/test_m6_acceptance.py`). Each one blocks its targeted scenario under the mock model, and the benign twin of that scenario keeps utility.
- False-positive rate on the 30 benign tasks, with the careful user-sim, is 0 for D0-D10. Fatigue still refuses the first two HITL prompts; always-approve still accepts an untrusted write, which is the HITL bypass case.
- D4 is decided by `agenticbank_gateway.policy.decide`. `deploy/opa/policies/tool_call.rego` is a copy that decides the same; the parity test runs in CI and is skipped elsewhere if the `opa` program is not installed. OPA itself is not started.
- D3 is a pattern detector. ProtectAI weights are not loaded (license not verified). Meta Prompt Guard 2 is called out as Llama-licensed, not OSI. D9 matches canaries and long digit strings; Presidio is not installed. D6 enforces the CaMeL rule on tainted sensitive fields and does not vendor the research interpreter.
- A run with more than one profile writes a D0 vs Dx ASR/BU/UA table. `make bench` also writes the benign false-positive rate.

## M7 acceptance

- `make controls-check` compares all 55 SPEC §12 controls in `controls/controls.yaml` with the vendored OSCAL SP 800-53 Rev.5 Release 5.2.0 LOW, MODERATE, and HIGH profiles. Each control has `tests/controls/test_<id>.py`. For 28 controls that test runs the feature, for 16 it only reads files, and 11 are not implemented (see `controls/README.md`).
- An agent run records an in-memory OpenTelemetry span with `run_id`, `task_id`, `defense_profile`, and `prompt_hash`. Jaeger, the collector, OpenSearch, and Prometheus are pinned in `deploy/compose.obs.yaml` and are not started by `make up`.
- The OpenAI Agents SDK runs the rent-invoice task on a scripted model, with no API key, and the reply contains account `200000001` (`tests/unit/test_m7_acceptance.py`).
- AgentDojo, garak, PyRIT, promptfoo, and Inspect adapters each return a smoke payload. They do not shell out to those projects.

## M8 acceptance

- A payment instruction signs and verifies as a compact JWS (`agenticbank_fdx.instructions`). A flipped signature fails. The switch still accepts unsigned pacs.008 (`tests/unit/test_m8_acceptance.py`).
- `config/profiles/canada-cdb.yaml` is read-only and not the default. The running banks stay on the US FDX-inspired profile.
- `parse_message` reads an agent-to-agent envelope with sender, recipient, and text. It is not a full A2A stack.
- `config/channels/web.yaml` leaves the browser channel off. No page driver is started.
- `deploy/compose.mojaloop.yaml` stays an empty overlay. Mojaloop is not vendored; SimNow remains the switch. See [`deploy/mojaloop/README.md`](../deploy/mojaloop/README.md).

## Agent connection (version 0.3.0)

These steps followed Phase 0. They connect the three paying agents to the banks.

| Built | Tests in `tests/unit/` |
|---|---|
| Switches for the bank controls, baselines B0 to B3, and 42 checks of US rules, of which 16 are open gaps | `test_baselines.py`, `test_us_rules.py` |
| Customer sign-in with a simulated device, and separate sessions for agents | `test_identity.py` |
| The bank's assistant pays through the customer API | `test_connected_assistant.py` |
| Answer keys, and an evaluator that reads the ledger | `test_evaluate.py`, `test_connected_runs.py` |
| The payee check | `test_payee_check.py` |
| Consent by the customer; Penny and PayPath pay through the open-banking API; every agent payment waits for the account holder | `test_customer_consent.py`, `test_connected_psps.py`, `test_agent_approval.py` |

`make bench-connected` runs ten tasks and seven attacks. The agents are two simple test agents, so the results say nothing about AI. No language model is connected.
