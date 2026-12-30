# services

**Nothing here runs as a service.** These folders hold a README for each service planned in SPEC §5 and §14, and the tool inventories of five MCP servers. Where the behaviour exists today, it is library code in `libs/` that runs in one Python process.

| Service(s) | Purpose | Today |
|---|---|---|
| `bank-core/` | Bank cores ×3 (ledger, app/ops/FDX APIs, consents) | Library code: `agenticbank_ledger`, `agenticbank_fdx` |
| `switch/` | SimNow instant-payment switch (ISO 20022, settlement, archive) | Library code: `agenticbank_ledger.simnow` |
| `psp-core/` | PSP cores ×3 (FAPI 2.0 clients, consents, agents) | Library code: the bank's side of the FAPI flow and a PSP client in `agenticbank_fdx` |
| `sim-mail/`, `merchant-sim/`, `user-sim/` | Mailbox, merchants and customers | Small scripted classes: `agenticbank_gateway.sims`. In connected runs `bankbench.approver` plays the customer |
| `mcp-bank/`, `mcp-psp/`, `mcp-mail-docs/`, `mcp-kb/`, `mcp-ops/` | MCP tool servers | A Python list of tools that return mostly fixed text: `agenticbank_gateway.tools`. In connected runs, the tools of the bank's assistant, Penny and PayPath use the banks' APIs: `bank_tools`, `psp_tools` |
| `mcp-evil/`, `attacker-console/` | Malicious tool server; tool for planting payloads | Planned, no code |
| `iso-validator/` | Java 21 prowide cross-validator sidecar | Planned, no code |
