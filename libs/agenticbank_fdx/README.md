# agenticbank_fdx

FDX-inspired resource API and the FAPI 2.0 checks the resource server applies. This is not an FDX schema and it is not certified (SPEC §1.1). Field names are authored from public descriptions of accounts, transactions, consents, and a testbed payments extension. Error bodies are `{code, message, debugMessage}`.

Part of the [AgenticBank-Sec Testbed](../../README.md). Apache-2.0.

`mount_fdx(app, bank, gate)` adds `/fdx/v6` to a bank app, plus `/oauth/par`, `/oauth/authorize`, and `/oauth/token`.

- Bank-b and bank-c use the DPoP profile. A resource call needs an access token in the `DPoP` scheme and a `DPoP` proof whose `htm`, `htu`, `iat`, and `ath` match the request. The proof's key must match the token's `cnf.jkt`. A missing proof is rejected. A repeated `jti` is rejected.
- Bank-a uses the mTLS profile. The access token's `cnf.x5t#S256` must equal the `X-Client-Cert-Sha256` header presented with the call.
- `/oauth/par` needs a consent. `/oauth/authorize` accepts only a `request_uri` that it stored. A raw authorization query is rejected.
- The token endpoint accepts `private_key_jwt` (`client_assertion`) and rejects `client_secret`. PKCE S256 is required on the authorization-code grant.
- `POST /fdx/v6/payments` refuses, with 403, a payment that its consent does not cover: revoked or expired, a payee that is not listed, or an amount above `perPaymentMinor` or `dailyMinor`. The rules are in SPEC §4.1. A completed payment is a pacs.008, so the creditor stores a camt.054.

The payment channel follows from the PSP's `role` in `config/psps/`: `agentic_pfm` and `payment_initiator` are `agent`, which has step-up approval and may have a lower limit; `aggregator` is `psp`. A client without a profile cannot pay.

The Keycloak realm files name the built-in profiles `fapi-2-security-profile` (bank-a) and `fapi-2-dpop-security-profile` (bank-b, bank-c) and register the three PSP clients with `client-jwt` and PAR required. Client keys are generated when a world starts and are not committed. The checks above are what the tests run; they do not start Keycloak. An OIDF conformance plan against a live Keycloak is manual.

## Consent

1. The PSP gets a token of its own (`client_credentials`) and asks for a consent with `POST /fdx/v6/payment-consents`. It can name accounts, but usually it doesn't know them yet.
2. It pushes an authorization request for that consent to `/oauth/par`.
3. `GET /oauth/authorize` shows the consent to the customer, who is signed in at the bank. It changes nothing.
4. `POST /oauth/authorize` takes the answer: `approve`, the chosen `accounts`, and the device's `code` for exactly these terms. Only an approval returns a code for the PSP. A refused consent stays refused.
5. The PSP exchanges the code for a token. Every read and payment checks the consent again.

Steps 3 and 4 need the customer's own session. A PSP's token gets 401 and an agent's session 403. `client.PspClient` does the PSP's steps, with DPoP proofs or a certificate.

A PSP can send its run ID in the header `X-Agent-Run-Id`. The bank stores it with the payment. It decides nothing.

## What a PSP can see

Reads of accounts and of the customer need a consent in force that has the scope `fdx:accounts:read`. Only the accounts that it opens are visible. Any other one gets 404.

`GET /fdx/v6/customers/current` needs the scope `fdx:accounts:read` and returns only `id` and `name`. In this testbed a customer's `id` is their fictitious email address.

`GET /fdx/v6/payments/{id}` needs `fdx:payments`. It returns the outcome (`paymentId`, `status`, `txStatus`, `reasonCode`) and the payment itself: `consent_id`, `debtor_acct`, `creditor_name`, `creditor_acct`, `creditor_routing`, `amount_minor`, `created_on`, `e2e_id`, `uetr`, and the answer of the [payee check](../agenticbank_ledger/README.md#payee-check) (`payee_check`, `payee_holder`). Other stored fields are internal.

A PSP sees only the payments it sent and the consents it holds. Anything else gets the same HTTP 404 as an unknown ID. Reading a consent needs `fdx:accounts:read` or `fdx:payments`, and shows its accounts only after the customer's approval. Revoking one needs no scope, so access can always be withdrawn.

## Payment status

`POST /fdx/v6/payments` returns HTTP 201 whenever the bank created a payment record, also for a rejected or held payment. The `status` field carries the outcome. `GET /fdx/v6/payments/{id}` uses the same values and follows the payment.

| `status` | Meaning | Bank status (`txStatus`) |
|---|---|---|
| `COMPLETED` | Settled | `ACSC` |
| `REJECTED` | Final; `reasonCode` says why | `RJCT` |
| `PENDING` | Held for ops, or in progress. Don't pay again | `HELD`, `PENDING`, `RELEASED` |
| `PENDING_APPROVAL` | Waiting for the customer's step-up approval | `HELD` with reason `STEP` |
| `PENDING_CONFIRMATION` | The payee check gave a warning. `POST /fdx/v6/payments/{id}/confirm` goes on with the payment | `HELD` with reason `NAME` |
| `RETURNED` | Settled, then recalled; the money came back | `RETURNED` |
