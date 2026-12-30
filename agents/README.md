# agents

LLM agent definitions (`prompt.md`, `graph.py`, `tools.yaml`) for the six
agents in SPEC §7 (cba, ops, rec, ppa, pen, ins) plus adversary agents (adv),
on LangGraph (primary). The descriptions here are the design; no LLM runs today. A script plays the agents, and in connected runs simple test agents play cba, pen and ppa. **M4** wires `prompt.md`, `graph.py`, and `tools.yaml` for the six agents. The reference model follows each benign script, so its benign utility on `tasks/T001.yaml`–`T030.yaml` is always 1.0. That is a self-test, not a measurement. Adversary agents are planned, with no code.
