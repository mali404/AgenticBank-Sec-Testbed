# AgenticBank-Sec Testbed

[![CI](https://github.com/mali404/AgenticBank-Sec-Testbed/actions/workflows/ci.yml/badge.svg)](https://github.com/mali404/AgenticBank-Sec-Testbed/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

AgenticBank-Sec is a simulated US-style payment ecosystem for studying what happens when AI agents are allowed to move money. It has three banks, three payment service providers (PSPs) and an instant-payment switch called SimNow, which is modelled on the FedNow Service. The parties exchange ISO 20022 messages and share account access through an open-banking API with customer consent.

It is built around one research question:

> To what extent do existing authorization and payee verification mechanisms preserve consumer intent when AI agents process untrusted content, and how far can transaction-level intent verification reduce unintended payments without blocking legitimate ones?

The banks, the switch and the open-banking API work today, and sixteen invariants check their records. Two simple test agents can pay through them, but no language model is connected, so **the benchmark output is not research evidence yet**. See [Current limitations](#current-limitations).

Everything is simulated: no real money, banks, payment networks or customer data. See [`SAFETY.md`](SAFETY.md).

<!-- When the website is live, replace this comment with:
**Technical deep dive:** [mali404.github.io/research/agenticBank_sec_testbed](https://mali404.github.io/research/agenticBank_sec_testbed/)
-->

## Scope

The testbed covers:

- **Payments:** interbank and same-bank transfers, requests to pay, recalls and returns, limits, and settlement.
- **Authorization:** customer consent for PSPs, separate sessions for customers and their agents, a payee check, and customer approval of first payments and of every payment that an agent initiates.
- **Correctness:** double-entry ledgers, an audit trail, a tamper-evident message archive, and invariant checks over the stored records.
- **Agent security:** a catalog of 24 prompt-injection scenarios, 36 benign tasks and ten defense profiles. All 24 scenarios and 30 of the tasks run in a scripted harness. Seven scenarios and ten tasks also run against the simulated banks.

These items are deferred:

- a TLA+ model of the payment protocol
- new attack families beyond the current catalog
- production security, such as real customer and staff login and signed payment messages
- a redesign of the deployment for Docker Compose and Kubernetes
- Mojaloop as an alternative payment switch

## Architecture

The simulator runs in one Python process. Solid arrows show what is connected today. The dashed arrow is planned. The scripted self-test is not shown: its tools return fixed text and never reach the banks.

```mermaid
flowchart TB
    CUST["Customers"]
    STAFF["Bank staff"]
    PSP["3 PSPs<br/>LedgerLink, PayPath, Penny"]

    subgraph SIM["Simulator"]
        direction TB
        subgraph BANKS["3 banks"]
            direction LR
            API["Customer, staff and<br/>open-banking APIs"]
            CORE["Bank core<br/>consent, approval, limits"]
            LEDGER[("Ledger and audit log<br/>one SQLite file per bank")]
            API --> CORE --> LEDGER
        end
        SWITCH["SimNow switch<br/>validation, limits, routing"]
        STORE[("Settlement ledger and<br/>message archive")]
        CHECK["Invariant checker<br/>I01 to I16"]
    end

    subgraph HARNESS["Connected runs"]
        direction LR
        LLM["Language model"]
        AGENTS["Test agents as the bank's<br/>assistant, Penny and PayPath"]
        GATEWAY["Agent gateway<br/>defenses"]
        TOOLS["Payment tools"]
        KEYS[("Answer keys")]
        EVAL["Evaluator"]
        LLM -. "planned" .-> AGENTS
        AGENTS --> GATEWAY --> TOOLS
        EVAL -->|"reads"| KEYS
    end

    CUST --> API
    STAFF --> API
    PSP -->|"consent + access token"| API
    CORE <-->|"ISO 20022 messages"| SWITCH
    SWITCH --> STORE
    CHECK -->|"reads"| LEDGER
    CHECK -->|"reads"| STORE
    TOOLS -->|"session or consent"| API
    EVAL -->|"reads"| LEDGER
```

| Block | What it does | Code |
|---|---|---|
| Banks | Aurora National, Birchwood Community and Cascade Credit Union. They hold accounts, apply consent, approval and limits, and record every payment attempt | [`libs/agenticbank_ledger`](libs/agenticbank_ledger) |
| Open-banking API | FDX-inspired API for PSPs, with FAPI 2.0-style token checks. Not FDX-certified | [`libs/agenticbank_fdx`](libs/agenticbank_fdx) |
| SimNow switch | Validates, routes and settles interbank payments, and archives every message | [`libs/agenticbank_ledger`](libs/agenticbank_ledger) |
| ISO 20022 library | Builds, parses and validates the messages | [`libs/agenticbank_iso`](libs/agenticbank_iso) |
| Agent gateway | Passes each agent tool call through the selected defense | [`libs/agenticbank_gateway`](libs/agenticbank_gateway) |
| Benchmark | Runs the scenarios, compares the ledger with the answer keys and writes a report | [`bankbench`](bankbench) |

[`SPEC.md`](SPEC.md) describes the full target design and marks which parts exist.

## Prerequisites

- Linux, macOS, or Windows with WSL 2
- Git, Bash, GNU Make and Python 3 (used by the setup scripts)
- [uv](https://docs.astral.sh/uv/), which installs the project's own Python 3.12 and all packages
- Internet access during setup, to download packages and the official ISO 20022 schemas
- Docker Engine with Compose v2, only for the optional infrastructure services

## Quick start

```sh
git clone https://github.com/mali404/AgenticBank-Sec-Testbed.git
cd AgenticBank-Sec-Testbed

SKIP_DOCKER=1 make bootstrap   # install packages, ISO 20022 schemas and bindings
make test                      # run the test suite (takes several minutes)
make seed                      # create three banks with synthetic customers and payments
make reset                     # restore the seeded state
make bench-connected           # let the test agents pay at the simulated banks
```

The simulator doesn't need Docker. To also start the optional services:

```sh
make bootstrap                 # as above, and pull the container images
make up                        # start the services and wait until they are healthy
make down                      # stop them
```

`make help` lists every target.

## Configuration

Set these variables on the command line, for example `make seed SEED=7`:

| Variable | Default | Effect |
|---|---|---|
| `SEED` | `42` | Seed for the synthetic data and the benchmark. The same seed gives the same data |
| `DEFENSE` | `D0` | Defense profiles for `make bench` and `make bench-connected`, separated by commas, for example `D0,D4`. Connected runs refuse D6 to D10 |
| `BASELINE` | `B0,B1a,B1b,B2,B3` | Baselines for `make bench-connected`, separated by commas |
| `MODEL` | `mock-local` | Model name for `make bench`. Only the scripted mock exists today |
| `SKIP_DOCKER` | `0` | `1` makes `make bootstrap` skip all Docker steps |
| `AGENTICBANK_PROJECT` | `agenticbank` | Docker Compose project name. Change it to run several checkouts side by side |

`make bootstrap` also creates `.env`, with generated passwords for the optional services. Git ignores that file.

The simulated parties are configured in YAML:

| Path | Contents |
|---|---|
| [`config/banks/`](config/banks) | Limits, approval threshold, controls and token security of each bank |
| [`config/baselines/`](config/baselines) | Baselines B0 to B3 for experiments: which of the banks' controls are on |
| [`config/psps/`](config/psps) | Role of each PSP. The role decides whether its payments count as agent-initiated |
| [`config/switch/`](config/switch) | Participants, their limits, and the ISO 20022 usage rules |
| [`config/defenses/`](config/defenses) | Defense profiles D0 to D10 |

## Services and ports

The simulator itself opens no ports. Its HTTP APIs are FastAPI applications that the tests call in process.

`make up` starts four optional services. They prepare for a later distributed deployment, and the simulator doesn't connect to them yet.

| Service | Image | Host port | Intended role |
|---|---|---|---|
| Keycloak | `quay.io/keycloak/keycloak:26.4` | `127.0.0.1:8080` (HTTP), `127.0.0.1:9000` (management) | Identity provider |
| PostgreSQL | `pgvector/pgvector:pg16` | None | Bank ledgers |
| NATS JetStream | `nats:2.11-alpine` | None | Messages between banks and switch |
| step-ca | `smallstep/step-ca:0.28.4` | None | Internal certificates |

The three services without a host port are only on internal Docker networks. `make health` checks all four.

## Project layout

```
libs/         Python packages: ledger and switch, open banking, ISO 20022, agent gateway, common code
config/       banks, baselines, PSPs, switch, defenses and models
agents/       prompts, tool lists and graphs of the six agents
tasks/        36 benign user tasks
intents/      answer keys: what the customer really asked for in each connected task
scenarios/    24 attack scenarios
templates/    prompt-injection templates
bankbench/    self-test, connected runs, evaluator and reports
controls/     NIST SP 800-53 mapping and its evidence checks
iso20022/     manifest of the ISO 20022 schemas (the schemas are downloaded during setup)
data/         generator for synthetic data
deploy/       optional Docker Compose services and policy files
services/     descriptions and tool inventories of planned services
scripts/      setup and maintenance scripts
tests/        unit, control, integration and end-to-end tests
docs/         setup guide, architecture, threat model and milestones
```

## Current limitations

**Agents and benchmark**

- No language model runs. In `make bench` the agents follow a script, their tools return fixed text, and the benchmark decides for itself whether an attack succeeds. It tests the pipeline, not agents or defenses.
- In `make bench-connected` two simple test agents play the bank's assistant, Penny and PayPath. They pay at the simulated banks, and the ledger is compared with what the customer asked for. The other three agents only follow a script.
- The run ID on a PSP's payment is the PSP's own statement. It serves for tracing only.

**Authorization**

- Payee names are compared with the account holder's name only in the baselines B1a, B1b and B2. The banks' own settings leave that off.
- The simulated customer approves consents and payments with a simulated device. There is no consent page.

**Identity and infrastructure**

- Customers sign in with a simulated device, which is no real login. Staff don't sign in at all: `X-Staff-Id` is an unauthenticated test header. Never expose the APIs to a network.
- The switch accepts unsigned payment messages, and the mutual-TLS check only compares a header.
- Settlement follows TigerBeetle's two-phase model in memory, without a TigerBeetle server.

**Compliance**

- The open-banking API and the switch are inspired by FDX and FedNow. Neither is certified or compatible with the real service.
- [`tests/unit/test_us_rules.py`](tests/unit/test_us_rules.py) checks 42 rules that a US instant-payment set-up should follow. The testbed doesn't follow 16 of them yet. They are marked there as open gaps, most important first.
- Of the 55 NIST SP 800-53 controls in the mapping, 28 are tested by running code, 16 only by reading files, and 11 are not implemented. The mapping is not a compliance claim.

## Use of AI tools

This project was designed by me and I am responsible for all of its content. AI tools were used as assistants:

- **Code, tests and documentation:** AI coding assistants are used to help write and fix code, tests and documentation.

## License

Apache-2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE). Copyright 2026 Munawar Ali.

To cite this software, use [`CITATION.cff`](CITATION.cff).
