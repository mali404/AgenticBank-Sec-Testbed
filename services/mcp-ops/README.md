# services/mcp-ops

MCP tool server exposing bank ops/fraud tools (flagged payments, holds, recalls, returns, cases, freeze).

Planned as an MCP server (SPEC §5.5, also §7). Today the `mcp-ops` tools are entries in the Python list `agenticbank_gateway.tools`. They return fixed text, don't call the banks and move no money. `inventory.yaml` records a hash of each tool description; it is not checked when a tool is called.
