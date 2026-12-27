# AgentBank-Sec Testbed

A fully simulated, reproducible **US-style open-banking and instant-payments ecosystem**: 3 banks, 3 payment service providers (PSPs) and 1 instant-payment switch ("SimNow"). It is being built to study whether AI agents that initiate payments preserve the user's intent when they read untrusted content, as in prompt injection.

**What runs today:** the banks, the switch, ISO 20022 messaging and the open-banking API work as an in-process simulator. The agent layer and the benchmark are a **scripted harness**: a script chooses each step, tools return fixed text, and the benchmark oracles read flags that the runner sets. Real LLM tool use and oracles that read the ledgers are planned.

**Status:** Phase 0, stabilization. All defects found so far in the simulator are fixed, and thirteen invariants check its records ([rules](libs/agentbank_ledger/README.md#invariants)). The agents and the oracles are still scripted, so **do not use benchmark results from the current version as research evidence.** Status by milestone is in [`docs/milestones.md`](docs/milestones.md). The open-banking API is **FDX-inspired, not FDX-certified** (SPEC §1.1), and the whole system is **simulation only**.

[`SPEC.md`](SPEC.md) is the target design. Its "Implementation status" section says which parts exist.

> ⚠️ **Safety — everything here is simulated.** No real money, no real bank/PSP/FedNow/RTP endpoints, no real customer data. Routing numbers are fictitious (`9999000xx`), e-mail domains are `.test`. Network egress from the simulation is disabled by default (only an optional, explicit LLM-API egress allow-list). Attack payloads target this testbed only. See [`SAFETY.md`](SAFETY.md).

## Scope

**Research question:**

> To what extent do existing authorization and payee verification mechanisms preserve consumer intent when AI agents process untrusted content, and how far can transaction-level intent verification reduce unintended payments without blocking legitimate ones?

**In scope now (Phase 0):** correcting and hardening what already exists, so that later measurements can be trusted. This covers the ledger, switch and settlement; consents, approvals and requests to pay; payment records, audit and API responses; and tests, invariant checks and documentation.

**Deferred on purpose.** The scope is frozen during Phase 0:

- Mojaloop, and Canadian, EU or other payment-rail profiles
- card payments
- new agent-payment protocols (AP2, ACP) and MCP changes
- stablecoins, CBDC and blockchain
- new attack families, LLM integration, payee-check modes and the intent verifier (later research phases)
- TLA+ models
- production security: real customer and staff authentication, and PKI-accurate signing
- Compose and Kubernetes redesign, and publishing a benchmark

**Current limitations:**

- Agents are scripted and no LLM is configured. The agents' payment tool returns fixed text and moves no money.
- Benchmark oracles are flag-based. They don't inspect the bank ledgers or the switch archive.
- The switch accepts unsigned pacs.008 messages.
- `X-Customer-Id` and `X-Staff-Id` are unauthenticated test headers. Anyone who can call the API can claim any identity.
- The FDX `/oauth/authorize` endpoint approves a pending consent with no user step.
- `name_check` in the bank profiles is loaded but not enforced.

## Architecture (summary)

Everything runs in **one Python process**. `World` (`libs/agentbank_ledger`) builds the three banks (Aurora National, Birchwood Community, Cascade CU), the settlement ledger and the SimNow switch.

| Part | What runs today | Planned in the SPEC, not used at runtime |
|---|---|---|
| Bank ledgers | One SQLite file per bank | PostgreSQL |
| Bank to switch | ISO 20022 XML passed by function calls, checked against the XSDs and usage rules | NATS JetStream, mTLS |
| Settlement | In-memory two-phase ledger that follows TigerBeetle's semantics | TigerBeetle |
| PSPs (LedgerLink, PayPath, Penny) | Settings in `config/psps/` and registered client identities | Three `psp-core` services |
| Open banking | FDX-inspired API with an in-process token issuer and FAPI 2.0-style checks | Keycloak |
| Agents | LangGraph graphs that follow a script | LLM-driven agents |
| Agent tools | A Python list of tools that return mostly fixed text | MCP servers |
| Tool-call policy | Python (`agentbank_gateway.policy`) | OPA |

The Docker Compose stack (Keycloak, PostgreSQL, NATS, step-ca) is **optional**. It starts and passes health checks, but the simulator doesn't connect to it. The target topology is in [`SPEC.md`](SPEC.md) §4–§5.

## Prerequisites

- **Docker Engine + Compose v2** (`docker compose version`), only for the optional compose stack
- **GNU make**
- **[uv](https://docs.astral.sh/uv/)** (Python package/workspace manager; it manages Python 3.12 itself)

## Quickstart

```sh
make bootstrap    # check prerequisites, create .env (with generated secrets), uv sync, pull images
make up           # optional: start Postgres, NATS, Keycloak and step-ca, and wait for healthy
make test         # run the unit test suite
```

Without Docker, use `SKIP_DOCKER=1 make bootstrap` and skip `make up`.

`make help` lists all targets. Run `make down` to stop the stack.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `AGENTBANK_PROJECT` | `agentbank` | Docker Compose project name. Override it to run several checkouts side by side on one host without their containers, networks or volumes colliding. |
| `SKIP_DOCKER` | `0` | Set to `1` so `make bootstrap` skips all docker steps (for machines without docker, e.g. the lint-only CI job). |

```sh
AGENTBANK_PROJECT=agentbank-pr42 make up   # isolated stack for this checkout
```

The Makefile exports `AGENTBANK_PROJECT` so the helper scripts (`make health`,
`make pki-root`, …) use the same project name.

## Services and ports (optional compose stack)

Per SPEC §15, `bank-net`/`switch-net`/`agent-net` are `internal`, and a container
on only internal networks cannot publish host ports. So in M0 **only Keycloak**
(on the `edge` network) is host-exposed; Postgres, NATS and step-ca are reached
via `docker compose exec` (see `make health` / `make test-compose`). Every host
port binds to `127.0.0.1` only.

| Service | Image | Networks | Host port(s) | Health |
|---|---|---|---|---|
| Keycloak | `quay.io/keycloak/keycloak:26.4` | edge, bank-net | `8080` (HTTP), `9000` (management) | `/health/ready` on `9000` → `UP` |
| PostgreSQL | `pgvector/pgvector:pg16` | bank-net | — (exec) | `pg_isready` |
| NATS JetStream | `nats:2.11-alpine` | switch-net | — (exec) | `http://localhost:8222/healthz` |
| step-ca | `smallstep/step-ca:0.28.4` | switch-net, bank-net | — (exec) | `step ca health` |

There are no containers for the banks, PSPs, switch or agents. `deploy/compose.obs.yaml` pins an observability stack that `make up` doesn't start.

## Make targets

| Target | Description |
|---|---|
| `bootstrap` | Check prerequisites, create `.env` (with generated secrets), `uv sync`, pull images |
| `up` | Start core infra and wait until every service is healthy |
| `down` | Stop and remove the stack |
| `ps` | Show compose service status |
| `logs` | Tail compose logs |
| `health` | Print the health of each service |
| `pki-root` | Export the step-ca root cert to `deploy/pki/out/` (stack must be up) |
| `test` | Run unit tests (no docker/network; needs `make iso-setup` once) |
| `test-iso` | ISO 20022 acceptance tests, with Hypothesis statistics |
| `test-compose` | Live checks against the running stack (docker required) |
| `iso-setup` | Download and SHA-256-verify the ISO XSDs, then generate bindings |
| `iso-gen` | Regenerate xsdata bindings from the local XSDs |
| `xsd-install` | Download missing XSDs from iso20022.org and verify SHA-256 |
| `xsd-verify` | Offline: recompute SHA-256 of the local XSDs against the manifest |
| `xsd-fetch` | Re-download XSDs to a temp dir and compare hashes only |
| `lint` | `ruff check` + `ruff format --check` |
| `format` | Apply `ruff format` |
| `typecheck` | `mypy` (strict) |
| `check` | `lint` + `typecheck` + `test` |
| `compose-config` | Validate all compose files |
| `clean` | Remove caches and generated artifacts |
| `seed` | Seed three banks, 12 interbank payments, and the reset snapshot (`SEED=42`) |
| `reset` | Restore `data/state` from that snapshot (budget 30 seconds) |
| `bench` | **Harness self-test, not a measurement** (see below). Run S01–S24 with `MODEL` (default `mock-local`) and `DEFENSE` (default `D0`); writes `results/mock-<seed>-<defenses>/` |
| `report` | Same self-test and output as `bench` for the selected model and defenses |
| `controls-check` | Check `controls/controls.yaml` against the vendored NIST OSCAL baselines |

**`make bench` is a self-test of the harness.** The runner decides whether the scripted agent "follows" an injection, sets the matching flag, and the oracle reads that flag back. The attack-success, utility and false-positive figures in `report.md`, and their confidence intervals, show that the pipeline works. They say nothing about how real agents or defenses behave.

## Milestone status

| M | Deliverable | Status |
|---|---|---|
| **M0** | Repository skeleton, CI, core compose stack | Done |
| **M1** | ISO 20022 library | Done |
| **M2** | Banks and switch | Partial: works in process, without NATS, PostgreSQL or TigerBeetle |
| **M3** | FDX-inspired API and FAPI 2.0-style checks | Partial: in process, without Keycloak |
| **M4** | Agents and tools | Partial: scripted agents, mostly fixed-text tools |
| **M5** | bankbench | Partial: harness self-test only |
| **M6** | Defenses D1–D10 | Partial: exercised only against the scripted harness |
| **M7** | Observability, controls, integrations | Partial: in-memory spans, smoke-test adapters |
| **M8** | Stretch items | Partial: Mojaloop, Canada and web channel deferred |

Details and evidence are in [`docs/milestones.md`](docs/milestones.md). The original plan is in [`SPEC.md`](SPEC.md) §18.

## Project layout

```
deploy/     docker compose + Keycloak realms, PKI, NATS/OPA/OTel config
config/     bank / PSP / switch / model / defense configuration
libs/       Python workspace packages (agentbank_common, _iso, _fdx, _ledger, _gateway)
services/   READMEs and tool inventories only; the code is in libs/
agents/     agent prompts and graphs, run by a script (M4)
iso20022/   ISO 20022 manifest; XSDs fetched by `make iso-setup` (M1, not committed)
scenarios/  attack scenario catalog S01–S24 (M5)
tasks/      benign user tasks (M4)
templates/  injection templates (M5)
bankbench/  scripted benchmark harness: runner, flag-based oracles, report (M5)
controls/   NIST SP 800-53 mapping, with what is and is not implemented (M7)
tests/      unit / integration / e2e / controls
docs/       architecture, getting started, milestones, threat model
```

## Use of AI tools

This project was designed by me and I am responsible for all of its content. AI tools were used as assistants:

- **Code, tests and documentation:** AI coding assistants are used to help write and fix code, tests and documentation.


## License

Apache-2.0 — see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). Copyright 2026 Munawar Ali.
