# services/mcp-psp

MCP tool server exposing PSP tools to agents (invoices, payment consents, payment initiation, balances, bill pay).

Planned as an MCP server (SPEC §5.5, also §7). Today the `mcp-psp` tools are entries in the Python list `agenticbank_gateway.tools`. In the scripted self-test they return fixed text, or an invoice line from `MerchantSim`. They don't call the banks and move no money. In a connected run (`bankbench.deployment`), Penny and PayPath use `agenticbank_gateway.psp_tools`, which calls the open-banking API under the customer's consent and moves simulated money. `inventory.yaml` records a hash of each tool description; it is not checked when a tool is called.
