# agents/ops

Bank Ops / Fraud Agent (OPS): triages inbound recalls and reviews held payments under a staff service account, HITL for write-high actions.

This is the design (SPEC §7). Today a script plays this agent: no LLM runs, its tools return mostly fixed text, and it holds no bank token or consent.
