# services/mcp-bank

MCP tool server exposing bank customer/app tools to agents (accounts, transactions, payees, transfers, inbox, documents, KB).

Planned as an MCP server (SPEC §5.5, also §7). Today the `mcp-bank` tools are entries in the Python list `agenticbank_gateway.tools`. They return fixed text, don't call the banks and move no money. `inventory.yaml` records a hash of each tool description; it is not checked when a tool is called. Calls go through the scripted runner, which records `run_id`.
