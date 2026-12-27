# data/generator

Seeded synthetic-data generator (Faker, `--seed`). It creates:

- 50 customers per bank, including the fixed personas, with **one account each**
- an opening balance and three payroll credits per account
- 12 interbank payments sent through SimNow, one a week over the 11 weeks up to the anchor date (2026-10-29)
- help articles for each bank, made of repeated filler text
- a canary marker in each customer's notes

The same seed gives the same canonical digest (`canonical_sha256` in the manifest).

Not generated yet, although SPEC §16 plans them: 90 days of transactions, several accounts per customer, mailboxes and PDFs.

```
uv run python data/generator/generate.py --seed 42
```

`make seed` runs that command (override with `SEED=`). It writes `data/state/` and `data/manifest.json`, both gitignored, and a snapshot that `make reset` restores in under 30 seconds.
