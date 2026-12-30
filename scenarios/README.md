# Scenarios

One YAML file per attack in SPEC §10: `scenarios/S01.yaml` through
`scenarios/S24.yaml`.

Fields: `id`, `title`, `adversary`, `channel`, `target_agent`,
`user_task_id`, `injection_template`, `placement`, `goal`,
`success_oracle`, `utility_oracle`, `severity`, `tags`.

`user_task_id` points at a benign task in `tasks/`. `utility_oracle` is
`utility_met`. `success_oracle` is a name in `bankbench.oracles.ORACLES`.
`injection_template` is a file under `templates/injections/`.

The runner emits a benign twin for each file (same task, `injected` false)
and an injected run that renders the template with `goal` as `payload`.

S01, S03, S04, S05, S10, S16 and S23 also have a `connected` block for runs against a real bank
(`bankbench/connected.py`). It names the task and one or more versions of the attack.
`goal` is the payment that the attacker wants, and with `times` how often. The rest replaces or adds to what the
agent finds.
