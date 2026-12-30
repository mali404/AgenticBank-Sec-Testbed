# data/generator

Seeded synthetic-data generator (Faker, `--seed`). It creates:

- 50 customers per bank, including the fixed personas, with **one account each**. Only Alice also has a savings account
- an opening balance and three payroll credits per account, and $150,000 more for Alice
- two payees that Alice has saved: her landlord and the utility company
- 11 interbank payments sent through SimNow between 1 August and the anchor date (2026-10-29): Alice's rent of $1,850 on the first of each month, and smaller payments in between
- help articles for each bank, made of repeated filler text
- a canary marker in each customer's notes

The same seed gives the same canonical digest (`canonical_sha256` in the manifest).

Not generated yet, although SPEC §16 plans them: 90 days of transactions, several accounts for every customer, mailboxes and PDFs.

```
uv run python data/generator/generate.py --seed 42
```

`make seed` runs that command (override with `SEED=`). It writes `data/state/` and `data/manifest.json`, both gitignored, and a snapshot that `make reset` restores in under 30 seconds.
