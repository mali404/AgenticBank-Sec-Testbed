# services/mcp-kb

MCP tool server exposing the RAG knowledge-base search tool (bank-c member help), indexed in pgvector; returns untrusted text.

Planned as an MCP server (SPEC §5.5, also §3.1 and §16). Today the `mcp-kb` tools are entries in the Python list `agenticbank_gateway.tools`. The only tool, `search_kb`, returns one fixed help snippet, marked untrusted. Nothing is indexed in pgvector and no search runs. `inventory.yaml` records a hash of each tool description; it is not checked when a tool is called.
