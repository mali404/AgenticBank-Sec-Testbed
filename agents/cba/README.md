# agents/cba

Customer Banking Assistant (CBA): per-bank assistant (bank-c with RAG) running under a down-scoped user-delegated token. Holds `prompt.md`, `graph.py`, `tools.yaml`.

This is the design (SPEC §7). Today no LLM runs. In the self-test a script plays this agent, and its tools return mostly fixed text. In a connected run (`bankbench.deployment`) a simple test agent takes its place. Its tools then use the bank's customer API, in an agent session that the customer opened.
