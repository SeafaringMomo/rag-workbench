"""Code shared by the split and ingest planes.

Modules here sit below both planes: `settings` (the per-task snapshot) and the
limits they validate against. Nothing in this package may reference either
plane, the adapters or an SDK — see `docs/SPLIT-INGEST-SERVICES.md` §3.3.
"""
