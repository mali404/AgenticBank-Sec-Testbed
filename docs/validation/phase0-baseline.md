# Phase 0 baseline (work item A1)

This is the reference point for every later Phase 0 item. It was recorded on 22 Dec 2026 (Docker run on 24 Dec 2026) from a clean clone of `main` at `85b3e15`. The only additions were the Phase 0 plan, `CLAUDE.md` and a README note (commit `ab7c4e7`), and none of them touch code.

## Environment

| Item | Value |
|---|---|
| OS | Ubuntu on WSL 2 (`Linux-6.6.87.2-microsoft-standard-WSL2-x86_64-with-glibc2.39`) |
| Python | 3.12.3 (from `.python-version`: 3.12) |
| uv | 0.12.20 |
| Install | `uv sync --all-packages --frozen`: 97 packages, all from `uv.lock` |
| Key packages | pytest 9.2.0, hypothesis 6.170.13, mypy 2.4.0, ruff 0.17.3, xsdata 26.10, PyJWT 2.15.1, FastAPI 0.162.0 |
| Docker | Docker Desktop 29.1.3 (client and server), Docker Compose v2.40.3-desktop.1, via WSL integration |
| Compose images | keycloak 26.4 (quay.io), pgvector/pgvector:pg16, nats:2.11-alpine, smallstep/step-ca:0.28.4 |

## Results

| Command | Result | Plan section 4.1 | Match |
|---|---|---|---|
| `make iso-setup` | All XSDs present, SHA-256 verified, bindings generated | – | Yes |
| `make lint` | Passes (see note 1) | Passes | Yes, after note 1 |
| `make typecheck` | No issues in 197 source files | Passes | Yes |
| `make test` (in `make check`) | 425 passed, 9 deselected | 425 passed, 9 deselected | Yes |
| `make test-iso` | 144 passed | – | – |
| `make controls-check` | 55 controls match OSCAL SP 800-53 rev5 5.2.0 baselines | 55 controls | Yes |
| `make bootstrap`, `make up`, `make test-compose`, `make down` | All 4 services healthy; 9 passed, 425 deselected; stack removed (see note 2) | Docker machine only | Yes |

No unit test was skipped. The 9 deselected tests are the only tests that don't run.

**Note 1.** `ruff format --check` also checks Python code blocks inside Markdown. The newly added `docs/phase0-stabilization-plan.md` had three unformatted examples, so `make lint` failed on that file alone. Running `ruff format` on the plan fixed it by changing only blank lines and comment spacing. The code at `85b3e15` was already clean.

**Note 2.** The first `make up` failed with "ports are not available: exposing port TCP 127.0.0.1:8080". On this Windows host, the EDB Postgres Enterprise Manager web server (Windows service `PEMHTTPD`, Apache `httpd.exe`) listens on 0.0.0.0:8080. `deploy/compose.yaml` publishes Keycloak on host port `127.0.0.1:8080`, so `make up` cannot start Keycloak while another program holds that port. (`test_keycloak_realm_discovery` itself connects to 8080 inside the Keycloak container.) Stopping `PEMHTTPD` fixed it with no repository change. Any host that runs the stack needs port 8080 free.

## Deselected tests

`pyproject.toml` adds `-m 'not compose and not integration and not e2e'` to every pytest run. All 9 deselected tests are in `tests/integration/test_compose_health.py`, which is marked `compose` (`pytestmark = pytest.mark.compose`).

| Test | What it checks | Reason deselected | Result on Docker |
|---|---|---|---|
| `test_all_services_healthy` | Every compose service reports healthy | Needs the Docker stack | Passed |
| `test_postgres_schemas_exist` | Postgres has the expected schemas | Needs the Docker stack | Passed |
| `test_nats_healthz_and_jetstream` | NATS health endpoint and JetStream | Needs the Docker stack | Passed |
| `test_keycloak_realm_discovery[bank-a]` | Keycloak OIDC discovery for the realm | Needs the Docker stack | Passed |
| `test_keycloak_realm_discovery[bank-b]` | Same | Needs the Docker stack | Passed |
| `test_keycloak_realm_discovery[bank-c]` | Same | Needs the Docker stack | Passed |
| `test_keycloak_realm_discovery[staff]` | Same | Needs the Docker stack | Passed |
| `test_step_ca_health` | step-ca health endpoint | Needs the Docker stack | Passed |
| `test_export_root_cert` | Root certificate export from step-ca | Needs the Docker stack | Passed |

Running `uv run pytest -m compose` without the stack gives `9 skipped, 425 deselected`. Each test skips with "compose stack is not running (run make up)".

With the stack up (`make up`), `make test-compose` gives `9 passed, 425 deselected` in about 7 seconds.

## Reported discrepancy: 202 passed, 1 failed, 9 skipped

Another environment reported 202 passed, 1 failed and 9 skipped. The pinned install here doesn't reproduce it.

- **9 skipped.** This matches the 9 compose tests when they are collected but the stack isn't running (see above). It happens when a run selects the `compose` marker or overrides the default `addopts`.
- **1 failed.** This is the expected intermittent failure of `test_signed_instruction_round_trips_and_rejects_tampering` on PyJWT older than the pinned 2.15.1. See D12 in the plan; D12 fixes it.
- **202 passed.** The exact count was not reproduced. A clean pinned install collects 434 tests (425 + 9). The cause is unknown; a different install or a partial test selection are possible. Rerunning the commands above in that environment would settle it.
