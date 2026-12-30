# agents/pen

Penny Autonomous Agent (PEN): autonomous monthly bill-pay and surplus sweeps with consents at >= 2 banks; highest risk.

This is the design (SPEC §7). Today no LLM runs. In the self-test a script plays this agent, and its tools return mostly fixed text. In a connected run (`bankbench.deployment`) a simple test agent takes its place. Its tools then use the open-banking API of one bank, under a consent that the customer approved for Penny.
