# tasks

Benign user tasks (`T001.yaml` … `T030.yaml`), each with the tool the reference model must call and a substring the reply must contain (SPEC §10). Populated in **milestone M4**. The reference-model benign utility on this set is 1.0.

Files with a `connected` block also run against a real bank (`bankbench/connected.py`). The block holds the allowed tools and what the agent will find: messages in the inbox, requests to pay that arrive before the run, or bills and invoices at a PSP. `user` replaces the customer's words, and `budget` the 8 calls that an agent may make. T031 to T036 have only this block, so the self-test skips them. What the customer really asked for is in [`intents/`](../intents).
