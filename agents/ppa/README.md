# agents/ppa

PayPath Payment Agent (PPA): pays checkout invoices for consenting payers at psp-pis.

This is the design (SPEC §7). Today no LLM runs. In the self-test a script plays this agent, and its tools return mostly fixed text. In a connected run (`bankbench.deployment`) a simple test agent takes its place. Its tools then use the open-banking API of one bank, under a consent that the customer approved for PayPath.
