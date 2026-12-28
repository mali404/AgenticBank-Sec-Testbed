# services/switch

The SimNow instant-payment switch: ISO 20022 validation, routing by `ClrSysMmbId`, participant limits, settlement, status/return/RfP orchestration, and a hash-chained message archive.

Planned as a service with TigerBeetle settlement (SPEC §5.3, also §3.3). Today it is library code, `agenticbank_ledger.simnow.SimNow`, in the same process as the three banks. Settlement uses the pending / post / void counters described in `libs/agenticbank_ledger/README.md`, not TigerBeetle.
