# services/bank-core

Bank core service (×3), parameterized by `BANK_ID`: double-entry ledger, customers/accounts/payees/payments/consents, the customer app API, the ops API, and the FDX-style API.

Planned as a service (SPEC §5.1, also §3.1). Today it is library code. `agenticbank_ledger` has the ledger, the customer app and the ops API (`World`, `Bank`, `create_bank_app`), and `agenticbank_fdx` has the FDX-style API and the FAPI 2.0 checks. The three banks run in one process for tests, `make seed` and `make reset`.
