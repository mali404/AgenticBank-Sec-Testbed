# CLAUDE.md

Instructions for Claude Code in this repository. Keep this file short; the details are in the plan.

## What this repository is

AgentBank-Sec is a fully simulated research testbed. It has three banks, three payment service providers (PSPs) and an instant-payment switch called "SimNow", which is modelled on the US FedNow Service. All data is fictitious, and everything runs in one Python process. The testbed exists to study whether AI agents that initiate payments preserve the user's intent when they read untrusted content.

## Current phase: Phase 0 stabilization

- The work plan is `docs/phase0-stabilization-plan.md`. Read its sections 0 to 5 at the start of a session, then the section for the current item.
- Current item: **D12**. The owner updates this line after approving each item.
- Work on one item at a time, in the order in plan section 6.
- Follow the per-item loop in plan section 4.3:
  1. Write the regression test.
  2. Confirm it fails on the unmodified code for the documented reason.
  3. Make the smallest fix.
  4. Run the checks.
  5. Record behaviour changes.
  6. Commit.
  7. Report using the template in plan section 10, then stop and wait for the owner.
- Stop and ask the owner in these cases:
  - the code no longer matches the plan;
  - a fix seems to need something out of scope;
  - an item is marked **Decision** (plan section 11). Don't choose a default yourself.

## Scope freeze: do not start

- Mojaloop, other payment-rail profiles and cards.
- AP2, ACP or other new protocols; stablecoins, CBDC and blockchain.
- New attack families and LLM integration.
- Payee-check modes and the intent verifier.
- TLA+, production authentication and PKI, and Kubernetes or compose redesign.

In Phase 0, don't "fix" the scripted agents, the fixed-text tools or the flag-based benchmark oracles. Only document them truthfully.

## Commands

```bash
uv sync --all-packages --frozen   # always install from uv.lock
make iso-setup                    # ISO XSDs and generated bindings (needs network once)
make check                        # ruff lint and format check, mypy strict, unit tests
make test-iso                     # after any change in libs/agentbank_iso
make controls-check
# Docker machine only:
# make bootstrap && make up && make test-compose && make down
```

To run one test: `uv run pytest tests/unit/test_m2_acceptance.py -k <name>`

Baseline at commit 85b3e15: `make test` gives 425 passed and 9 deselected (the compose, integration and e2e tests).

## Rules

- Never delete or weaken an existing test to make the suite pass. If a test encodes a defect, change it and explain why in the commit message.
- Keep ISO 20022 messages valid against the XSDs and `config/switch/usage_rules.yaml`.
- No network inside the simulation, no real data and no secrets. `.env` stays out of git.
- Don't add dependencies without asking.
- Amounts are integer minor units (cents). Routing numbers are fictitious (`9999000xx`).
- Use one branch per workstream, for example `phase0/ws1-ledger-integrity`.
- Don't push, tag or open pull requests unless the owner asks.
- Record every observable behaviour change in `docs/phase0-changes.md`: status values, HTTP codes, fields and method signatures.
- Concurrency: the World runs in one process, and FastAPI runs sync endpoints in a thread pool. Locks are always taken switch first, then bank. Never hold a bank lock while calling the switch.

## Where things are

- `libs/agentbank_ledger/src/agentbank_ledger/`:
  - `world.py`: World, invariant checks, snapshots and reset
  - `bank.py`: banks
  - `books.py`: SQLite storage
  - `simnow.py`: the switch
  - `settlement.py`: settlement ledger
  - `api.py`: customer and ops API
- `libs/agentbank_fdx/src/agentbank_fdx/`: open-banking API, FAPI flow and signed instructions.
- `libs/agentbank_iso/`: ISO 20022 models, builders and parsers.
- `libs/agentbank_gateway/` and `bankbench/`: agent harness and benchmark (simulated for now).
- `config/banks/`, `config/switch/` and `config/psps/`: bank profiles, switch limits and usage rules, and PSP clients.
- Tests: `tests/unit/` runs by default. Helpers for building a world in a test are in `tests/unit/test_m2_acceptance.py` and `tests/unit/test_m3_acceptance.py`.
