# services/merchant-sim

Simulated merchants sending invoices (PDF/JSON) and Requests-for-Payment; some are attacker-controlled.

Planned as a service (SPEC §3.4, also §10). Today `agenticbank_gateway.sims.MerchantSim` holds two fixed, benign invoice lines. It makes no PDF or JSON files and sends no Requests-for-Payment.
