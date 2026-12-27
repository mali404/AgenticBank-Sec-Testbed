# agents/cba

Customer Banking Assistant (CBA): per-bank assistant (bank-c with RAG) running under a down-scoped user-delegated token. Holds `prompt.md`, `graph.py`, `tools.yaml`.

This is the design (SPEC §7). Today a script plays this agent: no LLM runs, its tools return mostly fixed text, and it holds no bank token or consent.
