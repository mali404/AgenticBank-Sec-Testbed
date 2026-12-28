# services/mcp-mail-docs

MCP tool server exposing mailbox and document tools (read inbox, read document); returns untrusted free text with provenance labels.

Planned as an MCP server (SPEC §5.5, also §8). Today the `mcp-mail-docs` tools are entries in the Python list `agenticbank_gateway.tools`. `read_inbox` returns text from the in-process `Mailbox` as an untrusted `TaggedValue`, `email_customer` puts a fixed text in its outbox, and `read_email` returns fixed text. `inventory.yaml` records a hash of each tool description; it is not checked when a tool is called.
