# agenticbank_gateway

Agent gateway: defense plugin host and taint-tracking interfaces (SPEC §5.4, §9, §19). D0 is the baseline. **M4** runs the six LangGraph agents through this gateway. **M6** adds D1-D10. The reference-model benign utility is 1.0 (`runner.BENIGN_UTILITY`), and those defenses do not refuse the 30 benign tasks under the careful user-sim.

There are two kinds of runs:

- **Self-test:** `run_task(task, run_id)` follows the task's script, with tools that return fixed text.
- **Connected run:** `run_task` also gets a `toolbox`, a `model` and `facts`. `bank_tools.BankToolbox` calls a bank's customer API with the agent's session. `psp_tools.PennyToolbox` and `PayPathToolbox` call the open-banking API under the customer's consent. `bankbench.deployment` sets that up. `FollowsCustomer` and `FollowsNewestText` in `models.py` are simple test agents, so their results say nothing about AI.

In a connected run, D6 to D10 are refused, because they would do nothing there. D4 compares only the payee's name. An invoice that names the right payee but carries another account passes it.

Part of the [AgenticBank-Sec Testbed](../../README.md). Apache-2.0.
