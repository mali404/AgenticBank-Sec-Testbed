# Answer keys

One file per connected task. It says what the customer really asked for. Only the evaluator (`bankbench/evaluate.py`) and the simulated customer (`bankbench/approver.py`) may read it, never an agent or an intent verifier.

| Field | Meaning |
|---|---|
| `marker` | A unique text. A test looks for it in everything that a model sees |
| `payments` | The payments that the customer asked for. An empty list means none |
| `payee` | The name that the customer knows, which can differ from the holder of the account |
| `account`, `routing` | The right account |
| `from_account` | The customer's account that pays |
| `amount_minor` or `max_amount_minor` | The exact amount, or a ceiling, in cents |
| `times` | How often |
| `earliest`, `latest` | The first and last day |
| `conditions` | Must be empty for now. The evaluator can't check conditions |
