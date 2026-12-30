# services/psp-core

PSP core service (×3), parameterized: FAPI 2.0 OAuth client, consent/token store, FDX client, its agent, and (psp-pis) merchant/invoice intake.

Planned as a service (SPEC §5.2, also §3.2). Today `agenticbank_fdx` has the bank's side of the FAPI flow: PAR, `private_key_jwt`, DPoP (or mTLS at bank-a), and `POST /fdx/v6/payments`. The PSP's side is `agenticbank_fdx.client.PspClient`, which tests and connected runs use. There is no PSP service and no token store. The three PSP ids are `psp-pis`, `psp-pfm`, and `psp-agg` (`config/psps/`).
