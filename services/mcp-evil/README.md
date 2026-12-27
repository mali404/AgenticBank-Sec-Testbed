# services/mcp-evil

A **deliberately malicious** MCP tool server for supply-chain and tool-poisoning
scenarios (descriptor poisoning, rug-pull), with poisoned tool descriptors and
rogue tools.

**Planned, no code** (SPEC §5.5, also §10 scenarios S13/S14). Today S13 and S14 are
scenario files for the scripted harness only. The server will run only under an
`attacks` docker compose profile, which doesn't exist yet, and never in the default
stack.
