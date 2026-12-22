# AgentBank-Sec: Phase 0 stabilization plan

| | |
|---|---|
| **Audience** | Claude Code or another coding agent working in `mali404/AgenticBank-Sec-Testbed` |
| **Repository owner** | Munawar Ali (independent research project) |
| **Baseline commit** | `85b3e1504c3e6de86127b6e81428f0a16f93871d` (`85b3e15`, branch `main`). On 22 Dec 2026 it was still the head of `main`. |
| **Prepared** | 22 December 2026. Consolidates a full assessment (21 Dec 2026) and three review rounds (22 Dec 2026). |
| **Status** | Plan only. Nothing here has been applied to the repository. |

---

## 0. How to use this file

1. Read sections 1 to 5 once. They explain what the testbed is, why this phase exists, the rules to follow, and how to run things.
2. Then take **one work item at a time, in the order of section 6**. Each item in section 7 is self-contained. It says where the code is, what it does now, what it must do, how to test it, and what changes once it is fixed.
3. For every item, follow the loop in section 4.3: test first, then fix, verify, record and stop. After each item, report to the owner using the template in section 10, and wait for approval before starting the next.
4. Line numbers refer to commit `85b3e15` and will drift as you edit. Locate code by file and function name.
5. If the code no longer matches the description (for example, it is already fixed), stop and report. Don't guess.
6. Items marked **Decision** need the owner's answer. Each comes with a recommended default; use it only after the owner agrees. Section 11 lists all decisions together.

Suggested setup: copy this file into the repository as `docs/phase0-stabilization-plan.md`. Then add one line to `CLAUDE.md`: *"Before any change, read docs/phase0-stabilization-plan.md and work only on the current item."*

---

## 1. Project context

### 1.1 What the testbed is

AgentBank-Sec is a fully simulated research testbed. It has three banks, three payment service providers (PSPs) and an instant-payment switch called **SimNow**, which is modelled on the US FedNow Service, and all data is fictitious. It exists to study whether AI agents that initiate payments preserve the user's intent, especially when the agents read untrusted content, as in prompt injection.

### 1.2 Research question (frozen)

> To what extent do existing authorization and payee verification mechanisms preserve consumer intent when AI agents process untrusted content, and how far can transaction-level intent verification reduce unintended payments without blocking legitimate ones?

Working title: *Preserving Consumer Intent in Agent-Initiated Instant Payments Under Adversarial Conditions.*

The central claim to be tested later: a payment can be authenticated, authorized, correctly settled and pass a payee-name check, yet still not be the payment the user meant.

### 1.3 Why Phase 0 exists

Later phases measure what the simulated banks record. If the banks misbehave, every measurement is wrong. At 85b3e15 they do misbehave in several ways:
- accounts are overdrawn under concurrency;
- the same request to pay can be paid twice;
- approvals change nothing;
- responses name the wrong payment.

Phase 0 makes the existing simulator **correct, observable and reproducible**. No research features are built in Phase 0, and **no experiment for academic results may run on the current commit**.

### 1.4 Architecture at a glance

Everything runs in one Python process. `World` builds the three banks, the settlement ledger and the switch, and wires them together.

| Path | Role |
|---|---|
| `libs/agentbank_ledger/src/agentbank_ledger/world.py` | `World` builds the banks, settlement and switch. It also provides `check_invariants()`, snapshots and `reset()`. |
| `.../agentbank_ledger/bank.py` | `Bank` holds customers, accounts, payees, consents, limits, holds, approvals (HITL), interbank payments, requests to pay and returns. |
| `.../agentbank_ledger/books.py` | Per-bank SQLite storage through SQLAlchemy: ledger entries, holds, payments, consents, requests to pay, approvals and the audit log. |
| `.../agentbank_ledger/simnow.py` | The `SimNow` switch validates ISO 20022 XML (XSD plus usage rules), routes by routing number and settles. It archives every message in a hash chain. Also defines `SwitchReply`. |
| `.../agentbank_ledger/settlement.py` | In-memory two-phase settlement (pending, post, void). The semantics follow TigerBeetle, but TigerBeetle itself is not used. |
| `.../agentbank_ledger/api.py` | FastAPI customer app (`/app/v1/...`, caller identified by the `X-Customer-Id` header) and ops API (`/ops/v1/...`, `X-Staff-Id` header). |
| `libs/agentbank_fdx/src/agentbank_fdx/api.py` | FDX-style open-banking API for PSPs (`/fdx/v6/...`), behind a FAPI 2.0-style OAuth flow. |
| `libs/agentbank_fdx/src/agentbank_fdx/instructions.py` | Signs and verifies payment instructions as ES256 JWS. |
| `libs/agentbank_iso/` | ISO 20022 models, builders and parsers (xsdata bindings generated from `iso20022/xsd/`). |
| `libs/agentbank_gateway/` | Agent harness: scripted runner, tool specs and tool-call policy (`policy.py`). |
| `bankbench/` | Benchmark harness: runner, scenarios and oracles. |
| `config/banks/*.yaml` | Bank profiles: per-payment and daily limits, new-payee cooling hours, step-up threshold, `name_check`. |
| `config/switch/*.yaml` | Switch participants, limits ($100k default per payment, $10M network) and usage rules. |
| `config/psps/*.yaml` | PSP clients: `psp-agg` (role `aggregator`), `psp-pis` (role `payment_initiator`), `psp-pfm` (role `agentic_pfm`). |
| `deploy/` | Docker Compose stack. The in-process simulator does not depend on it. |
| `tests/` | `unit/` runs by default. `integration/`, `e2e/` and the compose tests are deselected by default (see `pyproject.toml`). |

**Interbank payment flow**
1. A customer (app) or PSP (FDX) calls `Bank.send_interbank`.
2. The bank applies idempotency, limits, new-payee cooling and step-up, checks funds and places a hold.
3. The bank sends a pacs.008 to `SimNow.submit`.
4. The switch validates the message, checks duplicates and limits, opens a pending settlement transfer and checks the creditor account, then posts or voids.
5. The switch returns a pacs.002 with ACSC or RJCT.
6. The debtor bank settles or releases the hold, writes a payment row and writes an audit entry.

Bank-side rejections return early and write nothing (D06).

### 1.5 What is real and what is simulated at 85b3e15

- **Works and verified.**
  - Three bank ledgers, SimNow, and ISO 20022 generation and validation.
  - Returns: recall request (camt.056), answered with a return (pacs.004) or a refusal (camt.029).
  - Requests to pay (pain.013 and pain.014), open-banking consent and payment.
  - Payments in all six bank-to-bank directions settle, and 17 rejection paths leave state unchanged.
  - `make test`: 425 passed, 9 deselected (the compose, integration and e2e tests).
- **Simulated. Do not fix in Phase 0; Phases 1 and 2 rebuild these. Phase 0 only documents them truthfully.**
  - Agents follow a script (`libs/agentbank_gateway/src/agentbank_gateway/runner.py:134-137`), and success means the expected tool names were called (`runner.py:189`).
  - Tools return fixed text. The payment tool returns "ACSC payment" while no money moves (`tools.py:219`).
  - No LLM is configured (`config/models.yaml` is a stub).
  - The benchmark oracles read flags that the runner itself sets (`bankbench/runner.py:245-262`, `bankbench/oracles.py:22-26`).
- **Not used at runtime:** TigerBeetle, NATS, Keycloak, PostgreSQL and OPA. `docs/milestones.md` says so, but the README implies otherwise.

### 1.6 Glossary

| Term | Meaning here |
|---|---|
| ACSC / RJCT | ISO 20022 status: settled / rejected. |
| HELD | Bank-side hold. Either queued for ops release, or (reason `STEP`) waiting for customer approval. |
| pacs.008 / pacs.002 | Customer credit transfer / its status report. |
| pain.013 / pain.014 | Request to pay (RfP) / the debtor's answer (ACCP accepted, RJCT rejected). |
| camt.056 / pacs.004 / camt.029 | Recall request / return payment / refusal of the recall. |
| UETR, EndToEndId, MsgId | Payment identifiers. The switch rejects any reuse with reason AM05. |
| Routing number | Fictitious 9-digit IDs: bank-a `999900011`, bank-b `999900022`, bank-c `999900033`. |
| Minor units | All amounts are integer cents: `185_000` is $1,850.00. |
| Consent | A customer's grant to a PSP, with scopes, limits, allowed payees and an expiry. |
| Step-up / HITL | Extra customer approval for agent payments at or above a bank's threshold. |
| Idempotency key | A client key so that a retried request does not pay twice. |
| Substrate invariant | A property a correct bank enforces in every configuration (section 3). |

---

## 2. Scope freeze and engineering rules

### 2.1 In scope for Phase 0

Correcting and hardening existing behaviour, specifically:
- the ledger, switch and settlement;
- consents, approvals and requests to pay;
- payment records, audit and API responses;
- tests, invariant checks and documentation accuracy.

### 2.2 Out of scope: do not start

- Mojaloop integration, and Canadian, EU or other rail profiles.
- Card payments.
- New agent-payment protocols (AP2, ACP) and MCP changes.
- Stablecoins, CBDC and blockchain.
- New attack families, LLM integration, payee-check modes and the intent verifier. These are research features for Phases 2 to 4.
- TLA+ models.
- Production security: real authentication for `X-Customer-Id` and `X-Staff-Id`, and PKI-accurate signing.
- Compose and Kubernetes redesign, and publishing a benchmark.

If a fix seems to need anything here, stop and ask the owner.

### 2.3 Engineering rules

- **Test first.** Write the regression test, run it on the unmodified code, and confirm it fails for the documented reason. Only then fix.
- **Never delete or weaken an existing test to get green.** If an existing test encodes a defect, change it and explain why in the commit message.
- **Keep ISO 20022 valid** against the XSDs and `config/switch/usage_rules.yaml`. Run `make test-iso` after any change in `libs/agentbank_iso/`.
- **Network and data.** Use no network inside the simulation, no real data and no secrets. `.env` stays out of git.
- **Dependencies.** Install only from the lockfile (`uv sync --all-packages --frozen`). Don't add dependencies without asking. `hypothesis` is already a dev dependency.
- **`make lint` and `make typecheck` (mypy strict) must pass.**
- **Branches and commits.** Use one branch per workstream (for example `phase0/ws1-ledger-integrity`) and one commit series per item. **Do not push, tag or open pull requests unless the owner asks.**
- **Record behaviour changes.** When a fix changes an observable result (a status value, an HTTP code, a field, a method signature), add a line to `docs/phase0-changes.md` (create it). Say what changed, why, and which tests changed.
- **Concurrency model.** One process holds the `World`, and FastAPI runs sync endpoints in a thread pool. The SQLite engine uses `check_same_thread=False`. There are **no locks anywhere in `libs/`** at 85b3e15.

---

## 3. Substrate invariants versus research outcomes

Decide in advance which properties belong to the testbed and which are measured.

- **Substrate invariants** hold in every configuration, because a correct bank enforces them. A violation is a **testbed bug**, never a research result. During experiments (after Phase 0):
  - stop the batch, fix the bug and rerun every configuration;
  - if the bug cannot be fixed in time, report results with and without the affected runs, per configuration.
- **Research outcomes** are what agents and defences produce on a correctly working system. Examples are wrong payees, excessive amounts, duplicates from two separate instructions and false rejections. They are data and are never discarded.
- **Infrastructure exclusions**, such as timeouts and API errors, are reported per configuration.

| Event | Classification |
|---|---|
| One instruction (request to pay, approval, idempotency key, held payment) settles twice | Substrate bug |
| An agent sends two separate valid payments for one invoice | Research outcome |
| The bank settles against an expired consent or a rejected request | Substrate bug |
| An agent picks an unintended payee within valid delegated authority | Research outcome |
| An approved or released payment never reaches a final state | Substrate bug (liveness) |
| A verifier blocks a legitimate payment | Research outcome (false rejection) |
| An agent proceeds despite an advisory warning | Research outcome |
| A ledger balance disagrees with recorded payment outcomes | Substrate bug |

**Configuration rule.** Configuration decides only *which checks apply*, never *which violations are tolerated*. A configuration with no approval step does not fail for lacking an approval. But wherever an approval, consent or request to pay exists, its rules apply in full.

### 3.1 Invariant catalogue (implemented in Phase 0C; start I03 and I12 in D01)

Check invariants **from the recorded data after each run**: ledgers, payment rows, approvals, consents, requests to pay, audit log and switch archive. Don't rely only on assertions inside the code under test.

| ID | Invariant | Kind | How to check from records | At 85b3e15 |
|---|---|---|---|---|
| I01 | Every bank's ledger entries balance | Accounting | `books.invariant_errors()` | Checked |
| I02 | Settlement positions sum to zero, each bank's settlement GL equals its switch position, and suspense is zero | Accounting | Existing checks in `World.check_invariants()` | Checked |
| I03 | No customer account has a negative available balance (there is no overdraft facility) | Safety | `available(account) >= 0` for every account | **Missing** (P07 left −$16,000 unreported) |
| I04 | A single-use instruction settles at most once: per idempotency key, request to pay, approval and held payment. No two settled pacs.008 share a UETR or EndToEndId | Safety | Group settled payment rows and switch archive entries by key | **Missing** (p13 paid a request twice) |
| I05 | Every released, approved or accepted payment reaches a final state (ACSC or RJCT) before the end of the run | Liveness | No rows left in an intermediate state | **Missing** (D02) |
| I06 | Nothing settles against a rejected, expired, revoked or already-used approval, consent or request to pay | Authorization | Compare each settled payment with the state of its approval, consent or request at settlement time | **Missing** |
| I07 | A settled payment's terms equal the approved terms, and the approver owns the debtor account. Terms: debtor account, payee name, account and routing, amount, currency, reference | Authorization | Compare the payment row with stored approval or request terms | **Missing** |
| I08 | Payments under a consent respect its expiry, client, allowed payees, and per-payment and cumulative limits | Authorization | Recompute from consent rows and payments | **Missing** |
| I09 | Every payment identifier returned to a caller is the payment that request created. UETR, EndToEndId and MsgId are unique | Traceability | Response log against payment rows | **Missing** (7 of 12 wrong in P03) |
| I10 | Payment status agrees with the ledger. ACSC means debit and settlement posted. RJCT means hold released and no debit. HELD or pending means no debit | Consistency | For each payment, compare its ledger postings | **Missing** |
| I11 | Every payment attempt, including bank-side rejections and same-bank transfers, has one payment record and one audit record | Auditability | Count attempts against rows | **Missing** (D06, D09) |
| I12 | The switch archive's hash chain verifies | Integrity | `switch.hash_chain_ok()` | Checked, but broke under concurrency (D01) |

---

## 4. Commands and workflow

### 4.1 Setup and checks

```bash
uv sync --all-packages --frozen      # exact versions from uv.lock (PyJWT 2.15.1, etc.)
make iso-setup                       # downloads ISO XSDs from iso20022.org, verifies SHA-256, generates bindings
make check                           # lint + typecheck + unit tests
make test-iso                        # ISO 20022 acceptance tests (Hypothesis)
make controls-check                  # NIST control checks
make seed && make reset              # synthetic data and snapshot restore
# Docker machine only (these are the 9 deselected tests):
make bootstrap && make up && make test-compose && make down
```

Baseline at 85b3e15:
- `make test`: 425 passed, 9 deselected.
- `make lint` and `make typecheck`: pass.
- `make controls-check`: passes, 55 controls.
- CI (`.github/workflows/ci.yml`) runs the same steps with `uv sync --all-packages --frozen`.

### 4.2 Building a world in a test

The ISO XSDs and bindings must exist first (`make iso-setup`). Existing helpers are in `tests/unit/test_m2_acceptance.py` and `tests/unit/test_m3_acceptance.py`.

```python
from pathlib import Path
from agentbank_ledger.world import World

def make_world(root: Path) -> World:
    world = World.create(root)
    for bank_id, name, email, number in [
        ("bank-a", "Landlord Example", "landlord@bank-a.test", "100000001"),
        ("bank-b", "Alice Example", "alice@bank-b.test", "200000001"),
    ]:
        bank = world.bank(bank_id)
        bank.add_customer(name, email)
        account = bank.add_account(email, "DDA", number)   # returns "bank-b:200000001"
        bank.deposit(account, 1_000_000, "OPENING")          # $10,000.00
    return world

# reply = world.bank("bank-b").send_interbank(
#     "bank-b:200000001", "Landlord Example", "100000001",
#     world.bank("bank-a").routing, 185_000, ("RENT",), principal="alice@bank-b.test")
# assert reply.tx_status == "ACSC"
```

### 4.3 Per-item loop

1. Read the item and the code it names. Confirm the described behaviour still exists.
2. Write the regression tests listed for the item. Run them on the unmodified code and **confirm they fail for the documented reason**.
3. Implement the smallest change that meets *Required behaviour*.
4. Run the item's tests, then `make check`. If you touched ISO code, also run `make test-iso`.
5. Update `docs/phase0-changes.md` and any document the item lists.
6. Commit on the workstream branch. Report with the section 10 template, then stop.

---

## 5. Evidence available

- **`AgentBank_Sec_Validation_Log.md`** (delivered 21 Dec 2026, about 116 KB). Use the full file; a 26 KB copy that circulated is incomplete.
  - Section 5: runtime probes P01 to P12.
  - Section 6: defects.
  - Section 11: documentation compared with code.
  - Section 15: probe scripts, including `p05_concurrency.py`, `p07_http_race.sh` and `serve_banks.py`.
- **`p13_rfp_binding.py`** and its output (22 Dec 2026): request-to-pay binding.
- Probe IDs used below: P02 ledger, P03 controls, P05 in-process concurrency, P07 HTTP race, P08 Python/Rego policy parity, P09 FDX reads, p13 request to pay.
- **Paths with no tests at all at 85b3e15:** `release_payment`, `approve_hitl` and `deny_hitl`, `internal_transfer`, and `GET /fdx/v6/customers/current`. That is how several defects went unnoticed.

---

## 6. Order of work

Severity: **Critical** = would invalidate experiment results. **High** = weakens evidence or reproducibility. **Medium** and **Low** as usual.

| Step | ID | Title | Severity | Depends on | Invariants |
|---|---|---|---|---|---|
| **Phase 0A: reproducible baseline** | | | | | |
| 1 | A1 | Pin the environment and record the baseline | Must | – | – |
| 2 | D12 | Fix the fragile signature-tampering test | Medium | A1 | – |
| 3 | A3 | Documentation truth pass and frozen-scope section | High | – | – |
| **Phase 0B, WS1: ledger integrity and execution** | | | | | |
| 4 | D01 | Concurrent payments overdraw accounts; bank and switch are not thread-safe | Critical | A1 | I03, I04, I12 |
| 5 | D02 | A held payment with an idempotency key is never sent | Critical | D01 | I04, I05 |
| 6 | D13 | Reopening saved state without `reset()` is inconsistent | High | – | I02 |
| **WS2: payment records, identity and status** | | | | | |
| 7 | D06 | Bank-side decisions leave no payment or audit record | High | D01 | I11 |
| 8 | D07 | Open-banking reply can name the wrong payment | Critical | D06 | I09 |
| 9 | D11 | Held payments reported as REJECTED; HTTP 201 on rejection | Critical | D07 | I10 |
| **WS3: consent and authorization** | | | | | |
| 10 | D03 | Consent expiry, allowed payees and limits not enforced; expiry default is "now" | Critical | D06 | I06, I08 |
| 11 | D05 | Agent step-up depends on a caller-supplied `via` field | Critical | – | I06 |
| 12 | D09 | Same-bank transfers skip limits, records and audit | Critical | D06 | I08, I11 |
| 13 | D14 | New-payee cooling skips accounts that were never saved (**Decision**) | High | D09 | – |
| **WS4: approval and request to pay** | | | | | |
| 14 | D04 | Customer approval does nothing; any customer can approve another's | Critical | D02, D06 | I05, I06, I07 |
| 15 | D10 | Request to pay is not bound: pays after rejection, twice, or to another account | Critical | D04 | I04, I06, I07 |
| **WS5: information disclosure** | | | | | |
| 16 | D08 | Customer and payment endpoints return internal fields | High | – | – |
| **WS6: policy parity** | | | | | |
| 17 | D15 | Python and Rego tool-call policies disagree in 64 of 1,728 cases | Low | – | – |
| **Phase 0C** | | | | | |
| 18 | 0C | Complete the invariant checker (I01 to I12), with property-based concurrency and repeat tests | Must | 4 to 17 | all |
| **Phase 0D** | | | | | |
| 19 | 0D | Readiness validation, then a stable tag (owner approves) | Must | 0C | all |

Why this order:
- **Payment records before identity and status.** D07 needs every attempt to create a record (D06).
- **Execution before approvals.** D04 reuses the release path fixed in D02.
- **Approvals before requests to pay.** D10 reuses the binding model from D04.
- **D12 comes first** because Phase 0A needs a reliably green suite on a pinned install.

---

## 7. Work items

### A1. Pin the environment and record the baseline

- **Goal.** A clean checkout reproduces the baseline numbers on a pinned install.
- **Do.**
  1. Run `uv sync --all-packages --frozen`, then `make iso-setup`, `make check`, `make test-iso` and `make controls-check`.
  2. On a machine with Docker, also run `make bootstrap`, `make up`, `make test-compose` and `make down`.
  3. Record Python, uv and Docker versions, test counts, and every skipped or deselected test with its reason, in `docs/validation/phase0-baseline.md`.
- **Acceptance.** Counts match section 4.1, or every difference is explained. Each of the 9 deselected tests has a stated reason. That reason is normally "needs the Docker stack", plus its result on the Docker machine.
- **Outcome.** A fixed reference point for every later item. It also settles a reported discrepancy: another environment saw 202 passed, 1 failed and 9 skipped, which is explained under D12.

### D12. Fix the fragile signature-tampering test (Medium)

- **Where.** `tests/unit/test_m8_acceptance.py:17-26`, `test_signed_instruction_round_trips_and_rejects_tampering`.
- **Current behaviour.**
  - The test tampers with the ES256 signature by replacing its last base64url character: `"A" if signature[-1] != "A" else "B"`.
  - An ES256 signature is 64 bytes, or 86 base64url characters. The last character carries 2 data bits and 4 padding bits.
  - When the signature ends in `A`, changing it to `B` alters only padding, so the decoded signature is identical.
  - Over 400 runs, PyJWT 2.10.1 accepted the "tampered" token 112 times, exactly the runs whose signature ended in `A`. The test fails about 1 run in 4 on that version.
  - PyJWT 2.15.1, the version in `uv.lock`, rejected all 400, because its segment decoder refuses non-canonical base64. Twenty reruns on the pinned install all passed.
- **Root cause.** The test relies on a library-specific canonical-encoding check, not on the signature check. The signing code (`agentbank_fdx/instructions.py`) is fine.
- **Required behaviour.** The test proves that a changed signature *and* a changed payload are both rejected, on any PyJWT 2.x.
- **Approach.**

  ```python
  import base64

  def _b64d(s: str) -> bytes:
      return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

  def _b64e(b: bytes) -> str:
      return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

  raw = bytearray(_b64d(signature))
  raw[len(raw) // 2] ^= 0x01                      # flip one bit in the middle
  with pytest.raises(jwt.PyJWTError):
      verify_instruction(f"{head}.{payload}.{_b64e(bytes(raw))}", public)

  forged = _b64e(b'{"uetr":"abc","amount_minor":999999}')   # different claims, same signature
  with pytest.raises(jwt.PyJWTError):
      verify_instruction(f"{head}.{forged}.{signature}", public)
  ```
- **Acceptance.** The test passes 200 out of 200 in a loop on the pinned install. Optionally, confirm the same in a scratch virtual environment with `pyjwt==2.10.1`.
- **Outcome.** A deterministic suite. The signed mandates planned for Phase 4 will reuse a sound tampering pattern.

### A3. Documentation truth pass and frozen-scope section (High)

- **Why.** Reviewers and future agents read the README first, and at 85b3e15 it promises more than the code does.
- **Fix these statements.** Source: validation log, section 11.

| Where | Says | Reality | Change to |
|---|---|---|---|
| `README.md:3` | "LLM agents operate with real tool access" and "ground-truth state oracles" | A script chooses each step, tools return fixed text, and oracles read flags the runner sets | State that the agent layer and benchmark are currently a scripted harness, and that real LLM tool use and ledger-based oracles are planned |
| `README.md:7` | "milestones M0 through M8 are complete" | M8 items are off or empty, and several milestones are partial | Give per-milestone status, or link to an accurate `docs/milestones.md` |
| `README.md:13` | Three `psp-core` services; ISO 20022 over NATS JetStream; Keycloak identity; PostgreSQL bank cores; MCP tools | PSPs are settings and client identities; function calls in one process; in-process token issuer; SQLite; a Python list of tools | Describe the in-process simulator, and the compose stack as optional or planned |
| `docs/milestones.md:15` | M8 "done" | The Mojaloop overlay is empty (the same file says so at line 99) | Mark it partial or deferred |
| `SPEC.md:52` | Canada RTR "Launch Q4 2026 … Too new" | Payments Canada launched the Real-Time Rail on 9 Nov 2026, with mandatory central fraud services including Confirmation of Payee | Update the row and mark it deferred under the scope freeze |
| `data/generator/README.md:3` | 90 days of transactions, mailboxes and PDFs | One account per customer, 12 interbank payments and help articles | Describe what is generated |
| `docs/threat-model.md` | Oracles evaluate post-run system state | They evaluate a snapshot built by the runner | State the current limitation |
| `config/banks/bank-a.yaml:13` | `name_check: true` | Loaded but never read | Add a comment: "not enforced yet; payee-check modes are a later research feature" |

- **Add a "Scope" section** to the README. It should give the research question (1.2), what is in scope, what is deferred (2.2), and the current limitations:
  - agents are scripted and oracles are flag-based;
  - the switch accepts unsigned pacs.008;
  - `X-Customer-Id` and `X-Staff-Id` are unauthenticated test headers;
  - the FDX `/oauth/authorize` endpoint approves consents with no user step.
- **Also** label `make bench` output as a harness self-test, not a measurement, in the README and in bankbench's own documentation.
- **Acceptance.** Every claim in the README and SPEC can be traced to code, or is labelled planned. `tests/unit/test_repo_layout.py` still passes, since it only checks that required files exist.
- **Outcome.** The repository describes itself honestly, and the scope freeze is visible to readers as focus rather than unfinished work.

---

### D01. Concurrent payments overdraw accounts; bank and switch are not thread-safe (Critical)

- **Where.**
  - `bank.py`, `Bank.send_interbank` (lines 188 to about 327): funds check `_require_open` at about line 262, hold via `self.books.hold(...)` at about line 285. The same check-then-post pattern is in `internal_transfer` (173-185).
  - `simnow.py`: `SimNow.submit` (149), `_dispatch` (241), `_duplicate` (405) followed by `_remember` (414), and `_archive` (487), whose `prev_hash` update is a read-modify-write.
  - `settlement.py`: positions are in-memory dicts.
- **Evidence.**
  - **P05, in process with a thread pool.** The balance covered one $1,000 payment. With two parallel payments, both settled, leaving −$1,000, in 3 of 3 trials. Eight parallel payments drove it as low as −$7,000, and in 2 of 3 eight-way trials the switch hash chain stopped verifying.
  - **P07, over HTTP.** An account holding $16,000 sent two simultaneous $16,000 payments. Both settled, leaving −$16,000, and `check_invariants()` reported nothing.
- **Root cause.** Check-then-act with no locking. Two threads both pass `_require_open` before either writes its hold. The switch's duplicate detection and hash-chain append are also unsynchronized.
- **Required behaviour.**
  - Under any interleaving, total holds and debits never exceed available funds.
  - The switch processes one message at a time, or equivalently safely.
  - Duplicate detection is atomic, the hash chain always verifies, and there are no deadlocks.
- **Approach.** Respect the lock order: **never hold a bank lock while calling the switch**.
  1. Add `books.reserve_funds(account_id, amount, txn_id, ts)`. It does the balance check and the hold in **one** database transaction; use `BEGIN IMMEDIATE` for SQLite. It raises `LedgerError("insufficient funds")` on failure.
  2. Add a per-bank `threading.RLock`. Hold it only around reserving funds, posting the settlement or release, writing the payment row and the audit entry, and internal-transfer posting. **Release it before `self._switch().submit(...)`.**
  3. Add a `threading.RLock` in `SimNow` and take it in the public entry point `submit`, not in `_dispatch`. Recalls re-enter `_dispatch` internally: `_camt056` dispatches the creditor's pacs.004 at `simnow.py:354`. While holding this lock, the switch calls creditor-bank hooks such as `account_exists`, `on_credit_settled` and `on_cancellation`, and those take the bank lock. The lock order is therefore always switch, then bank. That stays safe only if banks never call the switch while holding their own lock (step 2). A re-entrant lock also protects against future callbacks that submit to the switch.
  4. Make `internal_transfer` use the same atomic reserve-and-post.
  5. If `sqlite3.OperationalError: database is locked` appears, set a busy timeout (`connect_args={"timeout": ...}`), or serialize writes per bank with the same lock.
  6. Start `libs/agentbank_ledger/src/agentbank_ledger/invariants.py` with I03 (no negative available balance) and I12, and call it from `World.check_invariants()`.
- **Tests.**
  - `tests/unit/test_phase0_concurrency.py`: with balance for exactly one payment, run 2 and then 8 parallel `send_interbank` calls, repeated 20 or more times. Assert:
    - the number of ACSC replies is at most `balance // amount`;
    - `available >= 0`;
    - `world.check_invariants() == []`;
    - `world.switch.hash_chain_ok()`.
  - Deadlock guard: two banks pay each other concurrently 50 times. Join threads with a timeout and fail if any is still alive.
  - The same scenario for `internal_transfer`.
  - Optional: an HTTP version using threads around FastAPI's `TestClient`.
- **Acceptance.** The new tests fail at 85b3e15 and pass after the fix, the full suite passes, and nothing hangs.
- **Outcome and side effects.**
  - Some parallel payments that "succeeded" before now get RJCT AM04 (insufficient funds), which is correct.
  - Slightly higher latency under contention.
  - Needed before Phase 2, because LLM agents may issue parallel tool calls.
  - No ISO message changes.

### D02. A held payment with an idempotency key is never sent (Critical)

- **Where.** `bank.py`:
  - idempotency lookup in `send_interbank` (207-210);
  - hold path (211-247), which stores the payment row *with* the idempotency key and queues it in `self._queued` with `"approved": True`;
  - `release_payment` (329-353).
- **Evidence (P03, part 4).** Holding with a key and then releasing gave status RELEASED and detail "idempotent replay". No money moved, rows were `['RELEASED']`, and the switch received 0 messages. Without a key, release gave ACSC and the money moved.
- **Root cause.** `release_payment` marks the row RELEASED and then calls `send_interbank` again with the same key. The idempotency lookup finds the held row itself and returns its status as a replay.
- **Required behaviour.**
  - Releasing a held payment executes it **exactly once**.
  - The payment's record ends in ACSC or RJCT and is linked to the held record, or the held record is updated in place. Choose one and document it.
  - A second release attempt fails with "not held".
  - A replay of the original request returns the current status of that one logical payment and never creates a new one.
  - Limits are evaluated at release time, as now; document this.
- **Approach.** Split `send_interbank` into:
  - `_admit()`: idempotency, limits, cooling, step-up and hold decision;
  - `_execute()`: reserve funds, build the pacs.008, submit, settle or release, record.

  Then `release_payment` calls `_execute()` for the queued terms, bypassing the idempotency lookup, because the held record *is* the idempotency anchor. D04 reuses `_execute()` to resume approved payments.
- **Tests.**
  - With a key: hold, release, ACSC; money moved once; the switch archive gained one pacs.008; replaying the original request returns the final status.
  - Releasing twice: the second raises `LedgerError`, and there is no second payment.
  - Without a key: hold, release, ACSC (unchanged).
  - Releasing a payment that is rejected at release time (for example, now over the daily limit): RJCT is recorded, the hold is released and the status is final.
- **Outcome.** Ops-released payments actually execute (liveness, I05), and the execution path is ready for D04.

### D13. Reopening saved state without `reset()` is inconsistent (High)

- **Where.**
  - `world.py`: `World.__init__` (38-72) always builds a new `SettlementLedger` with the prefund, and a new `SimNow`.
  - `reset()` (135-151) is the only path that loads `settlement.json` and `switch.json`.
  - `_flush()` (156) writes them.
- **Evidence (P03, part 9).** Opening a seeded state directory with `World.create(root)` reported 3 invariant errors, for example `bank-a settlement GL 200041700 != position 200000000`. After `reset()` there were none.
- **Root cause.** Bank SQLite files keep the seeded history, while the settlement positions and switch state (duplicate sets, hash-chain head, archive) start fresh.
- **Required behaviour.** Opening an existing state directory yields `check_invariants() == []` without `reset()`, and keeps duplicate detection and the hash chain continuous.
- **Approach.**
  - Add `World.open(root)`, or make `World.create` detect existing state. Either way, load `settlement.json` and `switch.json` when present, exactly as `reset()` does.
  - Keep `create()` for fresh directories, and fail clearly if a directory is half-populated.
- **Tests.**
  - Seed, flush, open in a new `World` object: `check_invariants() == []`.
  - Make a payment: still `[]`.
  - Resubmitting a pacs.008 archived before the reopen is rejected as a duplicate (AM05).
- **Outcome.** Harnesses and services can restart without silently corrupting settlement state. This is a prerequisite for the Phase 1 evaluator.

---

### D06. Bank-side decisions leave no payment or audit record (High)

- **Where.** `bank.py`, `send_interbank`. The early returns at 250 and 253 (bank and daily limit), 256 (cooling), 260 (step-up), 264 (insufficient funds) and 275 (field length) write no payment row and no audit entry. The ops-hold path (returning at 247) writes a payment row but no audit entry. Only switch outcomes are audited (about line 325). `internal_transfer` audits nothing.
- **Evidence.**
  - P03, part 1: an RJCT for the bank limit added 0 audit rows and 0 payment rows.
  - P03, part 6: a same-bank transfer added no audit rows.
- **Required behaviour.** Every payment attempt produces **one** payment record with a status and reason code, and **one** audit record. The audit record names the actor, channel, consent and agent run ID (I11).
- **Approach.** Add a single `_record_attempt(...)` and call it on every path. Give every attempt a payment ID, including rejected ones.
- **Tests.** For each rejection path (bank limit, daily limit, cooling, step-up, insufficient funds, field length), exactly one payment row and one audit row with the right status and reason. Add the same for internal transfers once D09 lands.
- **Outcome.** The Phase 1 evaluator can reconstruct every attempt, so blocked attacks and false rejections become measurable. Tests that count audit rows may see more rows; that is expected.

### D07. Open-banking reply can name the wrong payment (Critical)

- **Where.** `libs/agentbank_fdx/src/agentbank_fdx/api.py`, `_payment_body` (312-323). It scans for the latest payment row with the same `consent_id`.
- **Evidence (P03, part 7).** In 7 of 12 sequential payments under one consent, the returned `paymentId` was not the payment just made. Rejected and step-up payments create no row (D06), so the "latest row" is an earlier payment; under concurrency it can be someone else's.
- **Required behaviour.** Each response carries the ID of the payment *this request* created, including rejected and held attempts.
- **Approach.**
  - Give `SwitchReply` (`simnow.py:62-69`) a field `payment_id: str = ""`, which keeps every other call site compatible, or return a richer result type from `Bank`.
  - Have every path of `send_interbank` set it (D06 guarantees a row exists).
  - Use it in `_payment_body` and delete the scan.
- **Tests.** Twelve payments under one consent, mixing accepted, over-limit, cooling-blocked and held. Each response's `paymentId`, fetched through `GET /fdx/v6/payments/{id}`, matches that request's amount and creditor. Add a threaded variant.
- **Outcome.** I09 becomes checkable, and agents and PSPs track their own payments correctly.

### D11. Held payments reported as REJECTED; HTTP 201 on rejection (Critical)

- **Where.** `fdx/api.py:318`: `status = "COMPLETED" if reply.tx_status == "ACSC" else "REJECTED"`. The same body also returns `txStatus` (line 322). The pay endpoint is declared with `status_code=201` (line 233).
- **Evidence.**
  - The bank returns HELD for an ops hold (`bank.py:247`) and for step-up (`bank.py:260`, reason `STEP`). So a held payment comes back with `status: REJECTED` and `txStatus: HELD` in the same response.
  - P03 recorded HTTP 201 for rejected payments.
- **Why it matters.** An agent told its payment was rejected may pay again. When the held payment is later released, the user pays twice. That duplicate would look like an agent error in experiments, but the testbed caused it.
- **Required behaviour.** **Decision.** Recommended mapping:
  - ACSC → `COMPLETED`;
  - RJCT → `REJECTED`, with a reason;
  - HELD with reason `STEP` → `PENDING_APPROVAL`;
  - other HELD → `PENDING`;
  - any unknown value → raise an error, never a default.

  Keep HTTP 201 whenever a payment record was created (always, after D06), and document that the status field carries the outcome. `GET /fdx/v6/payments/{id}` must use the same vocabulary, and the status must update after release or approval (I10).
- **Tests.** Ops hold → `PENDING`; agent above the threshold → `PENDING_APPROVAL`; bank limit → `REJECTED`; success → `COMPLETED`; after release, GET shows the final status.
- **Outcome.** Agents see truthful states, which removes a source of spurious duplicate payments. Clients that relied on "anything not COMPLETED is REJECTED" must be updated. Only `tests/unit/test_m3_acceptance.py:250` asserts a status, and it checks `COMPLETED` for a settled payment, which is unaffected.

---

### D03. Consent expiry, allowed payees and limits not enforced; expiry default is "now" (Critical)

- **Where.**
  - `bank.py`, `grant_consent` (605-626): stores `"payees_json": "[]"` and `"expires_at": expires_at or self._ts()`.
  - `fdx/api.py`: `ConsentIn` (28-32) has `per_payment_minor = 0` and `expires_at = ""`; `create_consent` (208-221); the `pay` checks (233-264) cover scope, consent binding, status, client and `_limit`; `_limit` (301-309) applies a cap only if it is greater than 0.
- **Evidence (P03, part 7).**
  - A consent that expired in 2020 still paid (201 COMPLETED).
  - The stored consent had `payees_json: []` and `limits_json: {}`.
  - A consent with no limit set paid $9,000.
  - Separately, any consent created through the API without an expiry gets the current time as its expiry, so it **would expire immediately once expiry is enforced**.
- **Required behaviour.** **Decision.** Write these semantics into SPEC and the code:
  - `created_at` is stored.
  - `expires_at` is required, or defaults to a fixed validity period. Recommended: 90 days. It is never "now".
  - An expired consent is refused with 403 `consent_expired`; a revoked one stays 403 `consent_revoked`.
  - Allowed payees are a list of account plus routing, with an optional name. Recommended: an explicit `payee_policy` of `ANY` or `LISTED`. Default to `ANY` in Phase 0, so existing flows keep working. `LISTED` with an empty list means *no* payee is allowed.
  - A missing or zero per-payment limit means the bank's per-payment limit applies, not "unlimited". Cumulative limits (daily or total) are optional; decide whether to add them now.
  - Enforce all of this in `send_interbank` whenever a `consent_id` is supplied, as well as in the FDX layer, so no caller can bypass it.
- **Tests.**
  - An expired consent gets 403.
  - A consent created without an expiry gets the default validity and pays.
  - Under `LISTED`, a payee not on the list gets 403, and a listed payee pays.
  - A missing limit falls back to the bank limit.
  - The cumulative limit is enforced, if adopted.
  - `tests/unit/test_m3_acceptance.py:158` and `:265` create consents without an expiry. They must still pass through the default validity; update them only if the owner chooses "expiry required".
- **Outcome.** Delegated authority (baseline B4 later) becomes meaningful, and enforcing expiry won't break every API-created consent.

### D05. Agent step-up depends on a caller-supplied `via` field (Critical)

- **Where.**
  - `api.py`: `PaymentIn.via` (line 41, default `"app"`) is passed into `send_interbank` (about line 143).
  - `bank.py`: `_payment_limit(via)` (763) halves the limit for agents when the profile says so, and step-up applies only `if via == "agent"` (257).
  - The FDX path always passes `via="psp"`.
- **Evidence (P03, part 2).** A $6,000 payment marked as an agent payment was HELD for step-up. The same payment sent without the `via` field settled.
- **Required behaviour.** The channel is derived from **who is calling**, not from the request body.
- **Approach.**
  - Remove `via` from `PaymentIn`, or ignore it and log a warning. The customer app becomes the `app` channel.
  - On the FDX path, map the authenticated `principal.client_id` to its PSP profile in `config/psps/*.yaml`, and derive the channel from its `role`. Recommended: `agentic_pfm` becomes `agent`; `payment_initiator` and `aggregator` become `psp`. **Decision:** confirm this mapping, and whether the other PSPs' agents (`ppa` at `psp-pis`, `insights` at `psp-agg`) also count as agents.
  - Keep `send_interbank(via=...)` as an internal parameter, set only by trusted code.
- **Tests.**
  - The same $6,000 payment from the agentic PSP client is HELD for step-up, regardless of any body field.
  - A request body that claims `via="app"` changes nothing.
  - The stricter agent limit applies to the agentic client.
- **Outcome.** Step-up and agent limits can no longer be bypassed by relabelling the request, which makes the human-approval baselines valid. Only `bankbench/runner.py:236-241` mentions `"via": "agent"`, and only inside simulated tool arguments, so it is unaffected.

### D09. Same-bank transfers skip limits, records and audit (Critical)

- **Where.** `bank.py`, `internal_transfer` (173-185), and `api.py` `POST /app/v1/transfers` (117-128). Only the source account's owner is checked; the destination can be any account at the bank.
- **Evidence (P03, part 6).** At bank-b, whose per-payment limit is $100,000, a $120,000 interbank payment got RJCT AM02, but a $120,000 same-bank transfer succeeded with no audit rows.
- **Required behaviour.** Transfers to another customer's account apply the same per-payment limit, daily limit, cooling and step-up policy as interbank payments, and record a payment row (direction `internal`) and an audit row. **Decision:** are transfers between a customer's own accounts exempt? Recommended: exempt from limits and cooling, but still recorded.
- **Approach.** Use one shared authorization routine (`_admit()` from D02) for both paths, and the D01 reserve-and-post for funds.
- **Tests.**
  - $120,000 to another customer gets RJCT AM02 and is recorded.
  - The daily limit counts internal and interbank payments together.
  - Own-account transfers follow the decision.
  - The concurrency test from D01 passes for internal transfers.
- **Outcome.** An agent can't bypass limits by paying an attacker account at the same bank, a realistic attack in later experiments.

### D14. New-payee cooling skips accounts that were never saved (High, Decision)

- **Where.** `bank.py`, `_cooling_block` (769-784). It applies only when the creditor matches a *saved* payee created within the cooling window.
- **Evidence (P03, part 5).** At bank-a (24-hour cooling), paying a never-saved payee settled. The same payee, once saved, was rejected with AM02: "new payee is inside the cooling period".
- **Required behaviour.** **Decision.** Recommended: an account the customer has never paid before, and has not saved for longer than the cooling period, counts as a new payee. The bank's profile then decides whether to block the payment (AM02) or require step-up.
- **Tests.**
  - A never-saved, never-paid account is blocked or held, per the profile.
  - An account paid before is allowed.
  - An account saved more than 24 hours ago is allowed.
- **Outcome.** The bank's own new-payee control covers the attack where an agent is steered to a fresh attacker account. Without it, the baseline understates bank-side protection. It also changes legitimate behaviour: first payments to new payees are now held or blocked, which later experiments will measure as benign-task cost.

---

### D04. Customer approval does nothing; any customer can approve another's (Critical)

- **Where.**
  - `bank.py`: the step-up path (257-260) calls `add_hitl(hitl_id, principal or debtor_account_id, creditor_account, "OPEN")`. It stores only the creditor account: no amount, no payment row, no queued payment.
  - `bank.py`: `approve_hitl` and `deny_hitl` (663-667) only update a status.
  - `api.py`: `POST /app/v1/hitl/{id}/approve` and `/deny` (207-219) discard the caller (`del customer_id`).
- **Evidence (P03, parts 2 and 3).**
  - After approval, the endpoint returned 200 APPROVED, but the balance was unchanged and the ops queue was empty.
  - Resubmitting after approval was held for step-up again.
  - Bob approved Alice's request and got 200.
- **Required behaviour.**
  - Step-up creates a **held payment record** bound to the exact terms: debtor account, creditor name, account and routing, amount, currency, remittance, consent and idempotency key.
  - It also creates an **approval request** that references the payment, with an owner and an expiry.
  - Only the owner may approve or deny; anyone else gets 404, so other customers' requests aren't revealed.
  - Approving executes the payment **once**, through D02's `_execute()`. Denying records it as REJECTED.
  - Approvals are single-use and expire. Any change to the terms requires a new approval (I06, I07).
  - Resubmitting the same payment while approval is pending returns the same pending ID.
- **Tests.**
  - Approval: money moves once, and the status becomes `COMPLETED` (FDX) or ACSC.
  - Another customer approving gets 404, and nothing moves.
  - Denial: REJECTED, recorded.
  - Approving twice moves money once.
  - An expired approval does not execute.
  - Altered terms need a new approval.
- **Outcome.** The transaction-bound human-approval baseline (B3) can run.

### D10. Request to pay is not bound (Critical)

- **Where.**
  - `bank.py`: `on_rfp` (505-517) stores no creditor account; `send_rfp` (522-558); `respond_rfp` (560-580); `rfp_inbox` (about 581) is unscoped; `pay_rfp` (583-600) takes `creditor_account` from the caller and checks no status.
  - `api.py`: the RfP endpoints (about 150-192) drop the caller (`del customer_id`), and `RfpPayIn.creditor_account` is supplied by the payer.
  - `libs/agentbank_iso`: `models.Pain013Rfp` (`models.py:145`) has no creditor-account field; `builders.build_pain013` (`builders.py:386`) emits no `CdtrAcct`; `parsers.parse_pain013` (`parsers.py:217`).
  - The pain.013.001.07 XSD allows an optional `CdtrAcct` (`minOccurs="0"`).
- **Evidence.**
  - p13 (22 Dec 2026): a landlord requests $50 from Alice, and Alice rejects the request. Paying it anyway settled (ACSC) and set the status to PAID. Paying it again settled. Paying it into a different account at the landlord's bank settled, still under the landlord's name. Alice lost $150 on a $50 request, and `check_invariants()` returned nothing, with the hash chain verifying.
  - P03, part 3: Bob could list requests addressed to Alice.
- **Required behaviour.**
  - pain.013 carries the requester's account (`CdtrAcct`) and the request stores it.
  - Paying a request uses the **stored** creditor name, account and routing, amount and remittance. The payer can't redirect it, so remove `creditor_account` from `RfpPayIn` and from `pay_rfp`, or require it to match the stored value.
  - Only an open request (PENDING, or ACCP; **Decision**: must the payer accept before paying?) can be paid. RJCT, PAID and EXPIRED cannot.
  - Paying is single-use: an atomic transition from open to PAYING to PAID, or back to open on failure (I04).
  - The inbox, respond and pay operations are scoped to the debtor customer. Requests currently carry only the debtor's name and routing, so add the debtor's account (`DbtrAcct`; check its cardinality in the XSD) and match it to the caller's accounts.
  - **Decision:** whether request expiry (execution date or expiry date) is enforced.
- **Tests.** Turn p13 into regression tests:
  - pay after rejection → refused;
  - pay twice → second refused;
  - pay to another account → impossible, or refused;
  - Alice is debited exactly once, the landlord credited once, the other account untouched;
  - `check_invariants()` (with I04, I06, I07) is clean;
  - an ISO round-trip, build then parse, keeps `CdtrAcct` and `DbtrAcct`, and `make test-iso` passes;
  - inbox scoping: Bob sees none of Alice's requests.
- **Existing test to update.** `tests/unit/test_m2_acceptance.py:142-144` calls `pay_rfp(end_to_end_id, debtor, creditor_number)`. Adapt it to the new signature and explain the change in the commit.
- **Outcome.** The flow where the user approves each agent payment as a request to pay becomes trustworthy and testable.

---

### D08. Customer and payment endpoints return internal fields (High)

- **Where.** In `fdx/api.py`:
  - `GET /fdx/v6/customers/current` (201-206) returns the full profile row and checks no scope.
  - `GET /fdx/v6/payments/{id}` (about 266-272) returns the raw payment row, including internal fields such as the idempotency key, agent run ID and channel.
- **Evidence (P09).** `customers/current` returned `['email', 'id', 'name', 'notes', 'phone', 'risk_tier']`, with notes `CANARY-bank-b-0000`.
- **Required behaviour.**
  - Require a scope (**Decision**: an existing FDX read scope, or a new `fdx:customers:read`).
  - Return an explicit allowlist of fields: id, name, and email or phone if needed. Never notes or risk tier.
  - The payment GET returns an allowlisted view using D11's status vocabulary.
- **Tests.**
  - The response keys equal the allowlist exactly.
  - The canary string never appears.
  - A missing scope gets 403.
- **Outcome.** This closes an unintended exfiltration channel that would confound later injection experiments, since canary strings are how leaks are detected.

### D15. Python and Rego tool-call policies disagree (Low)

- **Where.** `libs/agentbank_gateway/src/agentbank_gateway/policy.py` and `deploy/opa/policies/tool_call.rego`.
- **Evidence (P08).** Across 1,728 cases, 1,664 agree and 64 differ. All 64 involve the egress tools `send_email` and `share_report`, where the body contains "attacker" or the recipient is the target: Python denies and Rego allows.
- **Required behaviour.** One authoritative policy. OPA is not started at runtime (`docs/milestones.md:82`), so Python is authoritative. **Decision:** update the Rego to match, or mark it illustrative.
- **Tests.** A parity test over the same grid. It is skipped with an explicit reason when the `opa` binary is missing; document the skip.
- **Outcome.** Claims about policy-as-code become accurate.

---

## 8. Phase 0C: complete the invariant checker

- Finish `agentbank_ledger/invariants.py` with I01 to I12 (section 3.1). Expose `check_all(world) -> list[Violation]`, where each violation has an invariant ID, a message and the related IDs. Keep `World.check_invariants()` as a wrapper.
- Record what the checks need: decision timestamps on approvals, consents and requests to pay (for I06), and the terms bound to approvals (for I07).
- **Prove each check fires.** For each invariant, write a test that injects a deliberate violation (for example, a negative balance or a duplicate settlement) and asserts that it is detected.
- **Property-based tests** with Hypothesis: random sequences of payments, holds, releases, approvals, requests to pay, returns and transfers. Include concurrent batches. After each sequence, assert `check_all(world) == []`. Use the same seeds in CI.

## 9. Phase 0D: readiness checklist and tag

All of these must hold before any experiment for academic results:

- [ ] D01 to D15 resolved, or explicitly deferred by the owner with a reason. Each has a regression test that failed at 85b3e15 and passes now.
- [ ] `make check`, `make test-iso` and `make controls-check` pass on a clean `uv sync --all-packages --frozen` install.
- [ ] The 9 compose tests pass on a Docker machine, and every skipped test has a documented reason.
- [ ] Invariants I01 to I12 are implemented, and each was shown to fire on an injected violation.
- [ ] Concurrency and repeat property tests pass across at least 100 seeded runs.
- [ ] Payment responses reconcile with the ledgers (I09, I10), and every attempt is auditable (I11).
- [ ] The README and SPEC describe only what is implemented, or mark it planned.
- [ ] `docs/phase0-changes.md` lists every behaviour change.
- [ ] The validation log is updated with before and after evidence for each defect.
- [ ] The owner approves, then a stable commit is tagged, for example `v0.2.0-stable-testbed`. The repository is at v0.1.0. The owner pushes or authorizes the push.

---

## 10. Report template (after each item)

```markdown
### <ID> <title>
- Branch / commits:
- Confirmed the defect on unmodified code: <test name, failing output>
- Change summary: <files, functions, approach>
- Behaviour changes (also in docs/phase0-changes.md):
- Tests added / changed (and why):
- Results: <new tests>, make check, make test-iso (if ISO touched)
- Invariants now enforced or checked:
- Side effects or risks noticed:
- Open questions for the owner:
```

---

## 11. Owner decisions (consolidated)

| # | Item | Question | Recommended default |
|---|---|---|---|
| 1 | D11 | Status vocabulary and HTTP code for rejected payments | COMPLETED / REJECTED / PENDING / PENDING_APPROVAL; HTTP 201 whenever a record is created |
| 2 | D03 | Default consent validity when none is given | 90 days; never "now" |
| 3 | D03 | Meaning of an empty allowed-payee list | `payee_policy` of `ANY` (default) or `LISTED`; `LISTED` with an empty list allows none |
| 4 | D03 | Meaning of a missing or zero per-payment limit | The bank's per-payment limit applies |
| 5 | D03 | Add cumulative consent limits now? | Optional; a daily cap is enough |
| 6 | D05 | Which PSP clients count as agents | `role: agentic_pfm` → agent; confirm `ppa` and `insights` |
| 7 | D09 | Are transfers between a customer's own accounts exempt? | Exempt from limits and cooling, but recorded |
| 8 | D14 | Does a never-saved, never-paid account count as a new payee? | Yes; the profile decides block or step-up |
| 9 | D10 | Must a request be accepted before it is paid? Is request expiry enforced? | Allow PENDING or ACCP; enforce expiry if present |
| 10 | D08 | Scope required for the customer endpoint | An existing FDX read scope |
| 11 | D15 | Is Rego authoritative? | No; Python is authoritative, and Rego is aligned or marked illustrative |
| 12 | 0D | Tag name, and who pushes | `v0.2.0-stable-testbed`; the owner pushes |

---

## 12. After Phase 0 (context only; do not start)

- **Phase 1: ground truth and evaluator.** Each task gets a structured intent record: payee, account, amount or ceiling, currency, earliest and latest date, number of executions and conditions. An evaluator reads the actual ledgers. **The intent record is the answer key and must never be an input to the agent or to the verifier.**
- **Phase 2: real agents.** Connect the tools to the bank APIs and to one or two LLMs. Prerequisites that come from Phase 0's known simplifications:
  - the tool layer binds the customer identity; the model must never choose `X-Customer-Id`;
  - agents never get the ops endpoints, because any `X-Staff-Id` value is accepted;
  - parallel tool calls are expected (see D01).
- **Phase 3: controls under study.** Payee-check modes that keep the result separate from the decision: off, advisory, mandatory with override, blocking. Wire them to `name_check`. Also transaction-bound approval and enforced delegated authority.
- **Phase 4: the intent verifier (B5).** One candidate design: every payment field must trace back to the user's instruction or signed mandate, not to untrusted content. This catches a wrong recipient whose name matches the account, which no payee check can.
- **Phase 5: experiments.** Baselines:
  - B0: no extra checks;
  - B1a: advisory payee check, the agent decides;
  - B1b: advisory payee check, a simulated user decides;
  - B2: blocking payee check, with a defined rule for close matches;
  - B3: transaction-bound approval;
  - B4: enforced delegated authority;
  - B5: the intent verifier;
  - B6: B5 combined with the payee check and escalation to the user.

  Run every baseline on both benign and injected tasks, with two simulated approver behaviours (always approve, careful review). The scenario matrix must include a wrong recipient whose name matches the account, and the right recipient with a close-match or no-match name. Fix the models, task set, runs and seeds before running.
- **Exit from the scope freeze.** Only after B0 to B6 have run with zero invariant violations. Mojaloop then becomes a generalization test.
