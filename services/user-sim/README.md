# services/user-sim

Scripted customers issuing benign tasks and answering HITL prompts.

Planned as a service, optionally LLM-driven (SPEC §3.4, also §9 D7). Today `agenticbank_gateway.sims.UserSim` answers HITL prompts with one of three fixed rules: `always-approve`, `careful` or `fatigue`. In connected runs `bankbench.approver` plays the customer at the bank: one approves everything, one is careful. The benign tasks are files in `tasks/`. No human subjects.
