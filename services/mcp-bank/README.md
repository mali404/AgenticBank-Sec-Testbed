# services/mcp-bank

MCP tool server exposing bank customer/app tools to agents (accounts, transactions, payees, transfers, inbox, documents, KB).

Planned as an MCP server (SPEC §5.5, also §7). Today the `mcp-bank` tools are entries in the Python list `agenticbank_gateway.tools`. In the scripted self-test they return fixed text, don't call the banks and move no money. In a connected run (`bankbench.deployment`), the bank's assistant uses `agenticbank_gateway.bank_tools`, which calls the bank's customer API and moves simulated money. `inventory.yaml` records a hash of each tool description; it is not checked when a tool is called. Calls go through the runner, which records `run_id`.
