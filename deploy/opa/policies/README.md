# OPA tool-call policies (Rego)

The Open Policy Agent policies that back defense **D4** (tool-call policy filter)
and control **AC-24** (access-control decisions made outside the LLM) live here
as `*.rego` files.

`tool_call.rego` is a copy of the D4 policy (SPEC §9, §12 AC-3/AC-24). The
authoritative policy is the Python function `agenticbank_gateway.policy.decide`:
it is the one that runs, and nothing starts OPA. Change both together.

`tests/unit/test_phase0_policy_parity.py` checks that both decide the same. It
needs the `opa` program on the `PATH` and is skipped without it. In CI it always
runs. `scripts/fetch_opa.sh <directory>` downloads the pinned version (Linux
x86-64). The copy expects booleans for `saw_untrusted` and
`case_evidence`, and an integer for `amount_minor`.
