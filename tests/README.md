# Test groups

The suite is split by the plane a test exercises, so a change to one plane can
be checked without running all of them:

| Group | Covers | Command |
|---|---|---|
| `control/` | the control plane: FastAPI routes, the browser contract, the service registry, jobs fan-out, settings, usage ledger, layout rules | `pytest tests/control -q` |
| `split/` | `rag-split`: parsing, the two chunkers, QA pairs, the staging store, the split app | `pytest tests/split -q` |
| `ingest/` | `rag-ingest`: strategies, ingest targets/profiles, the LightRAG engine and bridge, the ingest app | `pytest tests/ingest -q` |
| `storage/` | the storage port layer and both backends: direct SDK adapters, rag-store adapters, runtime selection, audit | `pytest tests/storage -q` |

`tests/support.py` holds helpers more than one group needs; a test must not
import a module from another group.

## Which groups a change needs

- a storage adapter, the runtime switch, or a port → `storage`
- a chunker, the parser, or staging → `split`
- a strategy, a profile, or the LightRAG engine → `ingest`
- a route, the browser contract, the ledger, or the services registry → `control`
- anything touching `shared/` or `config.py` → all four, plus `pytest tests -q`

`tests/test_web_ui.py` in `control/` cross-checks every URL in
`webui/src/api/endpoints.ts` against the OpenAPI document, so a new endpoint
needs `webui` rebuilt or at least `tests/control` run.

The full suite is still the gate before a commit that spans planes:
`.venv/bin/python -m pytest tests -q`.
