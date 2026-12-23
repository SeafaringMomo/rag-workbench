# Repository Guidelines

## Project Overview

rag-workbench is a single-user RAG workbench: it converts documents, indexes them,
and answers questions over them. There are two retrieval engines over the same
source text — a **native** chunk store (chunk → embed → Milvus) and an optional
**LightRAG** graph index (chunk → LLM entity/relation extraction → graph +
vectors).

Storage (Milvus, MinIO, Neo4j) is reached through a **storage port layer**, backed
either by rag-store — a separate service in its own repository (`rag-store`,
checked out beside this one) — or by the SDKs directly. This repository never
imports that package: it holds only the adapters
(`rag_workbench/adapters/{store,direct}/`) and the connection settings.

## Layout

```
app.py                 thin launcher: re-exports the app so `uvicorn app:app` works
rag_workbench/         the application package
  config.py            environment settings (relative paths resolve against the project root)
  paths.py             PROJECT_ROOT / WEBUI_DIR / DATA_DIR / LOGS_DIR / ENV_FILE
  logging_config.py    logging setup
  core/                model_registry, usage_store (SQLite ledger), settings_store,
                       object_store, object_keys (reversible key naming)
  parsing/             document_parser (unified document schema), mineru_client
  shared/              the two planes' contract: settings.py (the RunSettings
                       snapshot), chunks.py (Chunk + its two renderers),
                       staging.py (the local chunk-set store both planes read)
  split_plane/         document → slices: split (parse → chunk → stage),
                       ai_chunking (anchor-based semantic splitter), qa
                       (question/answer pairs), chunking, chunksets
  ingest_plane/        slices → index → answers: ingest (target profiles +
                       the strategy dispatcher), chat
  strategies/          the index destinations: base.py (protocol + request),
                       __init__.py (registry), char_chunk (native collection),
                       lightrag_graph (LightRAG index), engine_cache
  services/            conversion and engine plumbing: documents (parse,
                       materialize), conversions, embedding, engines,
                       lightrag_runtime, lightrag_bridge / lightrag_engine /
                       lightrag_ingest
  adapters/            storage adapters: store/ (rag-store `/v1`) and direct/
                       (Milvus, MinIO, Neo4j SDKs, plus the local JSON KV)
  ports/               the four storage interfaces, their data classes and the
                       shared input validation
  runtime/             the one place that decides which adapter backs each port
  audit/               storage_ops, the per-operation record both backends write
  api/                 app.py (assembly) + routes/ (split by domain; split, ingest,
                       settings are the two-page flow; internal/ is the services'
                       callback seam)
  proxy/               the control plane's clients for the two services, the
                       /api/jobs fan-out, and the local/remote switch
  apps/                the two services' entry points (split_app, ingest_app)
  core/ledger.py       the schema every process's ledger shares
webui/                 React 19 + TypeScript UI, built to dist/ and served at /
  src/api/             client.ts (the only fetch boundary), endpoints.ts, types.ts
  src/components/      Shell + shared ui; split/ and ingest/ hold page-specific parts
  src/pages/           one file per page
  src/styles/          tokens.css + app.css
scripts/               operational notebooks (Milvus / MinIO; gateway
                       authorization lives in the sibling create-oauth/)
tests/
LightRAG/              vendored trimmed LightRAG (MIT), imported from sys.path at runtime
```

`pyproject.toml` packages only `rag_workbench` and declares only this app's entry
point. The storage gateway and its tests live in the sibling `rag-store`
repository (its own `.env`, `pyproject.toml`, and `mcp-gateway` entry point).

## Commands

The virtualenv is `.venv` in the project root. It has **no pip**; install with
`uv pip install --python .venv/bin/python ...`. Run Python as `.venv/bin/python`.

```bash
.venv/bin/python -m pytest tests -q          # full suite (~50 s)
.venv/bin/python -m pytest tests/control -q  # one group (see tests/README.md)
.venv/bin/python -m pytest tests/control/test_x.py -q   # one file
.venv/bin/python -m uvicorn rag_workbench.api.app:app --reload   # dev server
.venv/bin/python app.py                       # same app, launcher path
.venv/bin/python -m rag_workbench.apps.split_app    # rag-split, :8101
.venv/bin/python -m rag_workbench.apps.ingest_app   # rag-ingest, :8102
```

Optional extras: `uv sync --extra dev`.

LightRAG is not a dependency: `services/lightrag_runtime.py` imports it from the
vendored `LightRAG/` tree checked into this repository (an installed `lightrag`
package wins if present). It is a trimmed MIT copy — see `LightRAG/VENDOR.md`
for what was removed and the keep-list to apply when re-syncing upstream.

The token chunker needs a tiktoken encoding, which LightRAG would otherwise
download from OpenAI's blob storage on first use. The two encodings are checked
in at `rag_workbench/vendor/tiktoken/` under tiktoken's own cache keys (sha1 of
the URL, not the upstream names) and adopted by
`services/chunking.use_vendored_tokenizer_cache()`; an explicit
`TIKTOKEN_CACHE_DIR` wins. `tests/conftest.py` refuses to start the suite when
they are missing or corrupt, because otherwise every chunking test blocks on a
DNS lookup that cannot succeed. See `rag_workbench/vendor/tiktoken/README.md`.

Frontend (needs Node 20+):

```bash
cd webui && npm install
npm run dev      # 5173, /api proxied to 8000
npm run build    # dist/, picked up by FastAPI on the next start
npm test         # vitest
```

The storage gateway is started from its own checkout (`cd ../rag-store`, then
`.venv/bin/python -m rag_store.gateway.main` or `rag-store`). This client speaks
its REST `/v1` surface, which is on by default; the MCP mounts are not used.
With `STORAGE_BACKEND=store` (the default) it must be running before an upload;
`STORAGE_BACKEND=direct`, or a `PORT_BACKENDS` override for one port, falls back
to the Milvus / MinIO / Neo4j SDKs.

## Architecture notes

**One switch picks the backend; the service layer never knows which.** Storage
is reached through four ports in `rag_workbench/ports/` (objects, vectors,
graphs, kv) and `rag_workbench/runtime/__init__.py` is the only module that
reads `STORAGE_BACKEND` / `PORT_BACKENDS`. `adapters/direct/` talks to the SDKs,
`adapters/store/` talks to rag-store's `/v1`, and both must pass
`tests/test_port_equivalence.py` — including the message an illegal input
produces. Never branch on the backend below `runtime/`: `tests/test_storage_runtime.py`
asserts `storage_mode()` appears nowhere else. Validation lives in
`ports/validate.py`, so a bad collection name is refused before either backend
sees it, and `audit/storage_ops.py` records every write so the direct path stays
comparable with the gateway's own audit log.

**Two engines, one model layer.** `rag_workbench/services/lightrag_bridge.py` adapts
the workbench `model_registry` to LightRAG's `llm_model_func` / `EmbeddingFunc`
contracts, so model selection and token accounting stay single-sourced. LightRAG
names its Milvus collections `<workspace>_<namespace>_<model>_<dim>d` and therefore
never reads or writes the workbench's own collection.

**LightRAG's storages are the SDK ones, for now.** `LIGHTRAG_VECTOR_STORAGE` /
`LIGHTRAG_GRAPH_STORAGE` select `MilvusVectorDBStorage` / `Neo4JStorage`, so
LightRAG's vectors and graph do not pass through the store port layer. Backing
them with rag-store's `/v1` needs collection-level custom columns, delete-rows-by-
filter, vectors on read-back and batch node/edge reads; the gateway has none of
them (2026-12-21; 记录见 rag-store 仓库的
`RAG-WORKBENCH-API-FEEDBACK.md`). The self-contained client
that will talk to it — `LightRAG/lightrag/kg/rest_store_client.py`, inside the
vendored tree so it never imports this package — is written and tested; the
storages above it wait on the store.

**Engines are exclusive, not layered.** `rag_workbench/services/engines.py` owns the
engine → storage map: `native` writes `MINIO_BUCKET` + `MILVUS_COLLECTION`,
`lightrag` writes `MINIO_BUCKET_LIGHTRAG` + LightRAG's collections + Neo4j. Ingest,
reindex and delete all branch on the `engine` column of the document row, and the
workbench chunk sizes are characters while LightRAG's are tokens — never copy one
into the other.

**Chunking is a step of its own.** `split_plane/chunking.py` holds the two shared
splitters: the workbench character chunker and LightRAG's own
`chunking_by_fixed_token` (with its `TiktokenTokenizer` and its pre-chunk text
normalisation). Never re-implement either — a lookalike tokenizer would make the
downloaded slices differ from the indexed ones.

**The AI splitter returns positions, not text.** `split_plane/ai_chunking.py` asks the
model for verbatim anchors and locates them with `str.find` in the original, so
model-generated text can never enter the index. An anchor that cannot be found is
dropped and counted (`manifest.dropped_anchors`), never guessed; a failed window
falls back to fixed splitting only when `AI_CHUNK_FALLBACK_FIXED` allows it.

**Two chunk-set layouts exist.** The legacy upload path uses
`split_plane/chunksets.py` (in the engine's MinIO bucket); the split page uses
`shared/staging.py` (the same four artifacts under `data/staging/<doc_id>/`).
New work goes through staging.

**Split and ingest are separate steps, deliberately.** `split_plane/split.py` writes
`data/staging/<doc_id>/{chunks.jsonl,chunks.md,text.txt,manifest.json}` and the
original; it touches no database and no gateway, so splitting works while storage
is down. `ingest_plane/ingest.py` then maps the three independent switches (MinIO,
Milvus, Neo4j) to a profile — `full`, `vectors` (skip KG), `graph`
(`NoopVectorDBStorage`) or `archive`, and dispatches the write to one registered
strategy. Both pages share the `jobs` / `job_items` / `job_steps` tables; never
add a second progress mechanism.

**A destination is a strategy, not a branch.** `strategies/` holds the
`IndexStrategy` protocol and a registry; `char_chunk` writes the native Milvus
collection and `lightrag_graph` writes LightRAG's index. The dispatcher
(`ingest_plane/ingest.py`) looks a name up and hands it one `IndexRequest` — it
names neither strategy. A new destination is a class plus one `register()` call,
and `tests/test_ingest_targets.py` proves it by registering a probe and watching
it run. Built-ins register at app startup and, idempotently, at dispatch, because
a direct caller has never run the lifespan hook.

**Three processes, one code tree, and no in-process fallback.** `rag-split`
(`apps/split_app.py`, :8101) and `rag-ingest` (`apps/ingest_app.py`, :8102) are
the only places splitting, ingest and the LightRAG engine run; the control plane
proxies every such call and holds no engine of its own. There is no switch that
runs a plane inside the control process: a mode that could do so would let two
places own one engine's working directory, and it would make the suite pass on a
path no deployment uses. Each service owns its ledger (`data/split.sqlite3`,
`data/ingest.sqlite3`); the control plane owns `documents` and the browser
contract. A service reports a document's outcome back through
`POST /internal/documents/{id}/state`, which only UPDATEs: a document the user
deleted while its split ran must not reappear. `/api/jobs` merges the two
services' ledgers and this process's own; a service that did not answer is named
in `X-Unavailable-Services`, and the three pages that list jobs render that as a
non-blocking notice rather than an empty page. `/api/health` gives the two planes
a row each, probed with its own short timeout instead of the 30-minute ingest
call timeout.

**The control plane can start the services, but still owns nothing in them.**
`api/services.py` keeps a registry of the children it spawned: it runs
`python -m rag_workbench.apps.<plane>_app` in a new session, records the PIDs in
`data/services.json`, and takes an `flock` on `data/services.lock`, so a second
control plane reports a conflict instead of racing the first. Three states stay
distinct — `running` (a child of this process), `external` (something answers on
the port that this process did not start: observed, never adopted, never
stopped) and `stopped`. It talks to a service only through `/v1/healthz` and
`/v1/jobs`; it never reads or writes a ledger, a job row or a setting. A stop
with jobs in flight is refused (409 carrying the count) unless forced, because
the service's own shutdown cancels them. `AUTO_START_SERVICES` (default true)
makes the lifespan bring both up, so one terminal is enough; the suite pins it
false in `tests/conftest.py` before `config` is imported, so no test spawns a
child.

**The callback address follows the bind address.** `CONTROL_SERVICE_URL` defaults
to `http://{HOST}:{PORT}` (`_control_url()` in `config.py`), falling back to the
loopback when `HOST` is a wildcard. A workbench bound to a LAN address does not
answer on 127.0.0.1, and a callback aimed there left every document at
`splitting` with the failure visible only in the service's log.

**The planes only point downward.** `shared/` holds what both planes agree on —
the `RunSettings` snapshot, `Chunk` and its renderers, the staging store.
`split_plane/` produces the artifact, `ingest_plane/` consumes it, and neither
imports the other. The handoff types live in `shared/` for exactly that reason: a
shared format imported from `split_plane` would make ingest depend on the
splitter. `tests/test_layout.py` asserts every direction statically.

**A task runs on a snapshot.** `shared.settings.RunSettings.snapshot()` reads
each UI-editable knob once, at submit time, and the job carries that object. A
run that resolved per call would change token size halfway through if the
settings page were saved mid-job. `None` at a service boundary means "take one
now", so an older caller is unaffected. Deployment values (endpoints,
credentials) are deliberately absent: they are not editable from the UI and every
process reads the same `.env`.

**Engine construction is serialised.** LightRAG reads `MILVUS_DB_NAME`,
`NEO4J_DATABASE`, `MILVUS_WORKSPACE` and `NEO4J_WORKSPACE` while *constructing*
storages, so `strategies.engine_cache.EngineCache` holds one global lock across
set-env → construct → restore. It keys engines by `(milvus_database,
neo4j_database, workspace, model_pair)` and the working directory by the first
three only: LightRAG allows several engines on one `workspace:namespace` but only
if they share a backing file, and refusing that is the
`SharedNamespaceBackingConflictError` a profile-keyed directory produced on
2026-12-20. `query_engine()` must pass the same model pair the strategy does, or
a read builds a second instance. Never construct a `LightRAGEngine` outside the
cache.

**Pre-chunked inserts go through LightRAG's `C` strategy.** The slices are
registered by a content hash of their text and returned from `chunking_func` only
for that insert, so the index holds exactly the downloaded slices and a concurrent
document cannot receive them. Do not use `ainsert_custom_chunks` — it hardcodes
`file_path="unknown_source"` and breaks citations.

**LightRAG is asynchronous, the service layer is synchronous.** `LightRAGEngine`
owns one event-loop thread and submits coroutines to it with
`run_coroutine_threadsafe`. Never drive an engine from its own loop thread — the
guard raises instead of deadlocking.

**One LightRAG engine, two callers.** Writes and reads must reach the *same*
instance: its working directory holds the document/entity KV shards and its
storages are bound to the resolved Milvus database and workspace. `ingest`
owns the pool, and `lightrag_engine.get_engine()` delegates to
`ingest.query_engine()`; never construct a `LightRAGEngine` for queries outside
the pool. The pool key uses `Targets.resolved_*`, so an unsanitised
`MILVUS_DATABASE` (e.g. `apptest-database`) cannot yield two engines.

**rag-store's API problems are reported, never adapted around.** If a store
call returns the wrong shape, a capability is missing, a field is undocumented,
or the contract forces an awkward client, write it into the `rag-store`
repository's `RAG-WORKBENCH-API-FEEDBACK.md` (symptom, reproduction, expected behaviour,
options with trade-offs) and tell the maintainer. Do not add a layer here that
compensates for the store's behaviour: the store is the one that should become
correct, and a private workaround leaves it broken for every other client. This
is not the same as a supported client-side mode — `STORAGE_BACKEND=direct`, the
TLS trust anchor and the token store are choices this project owns, not
corrections to the store.

**Object keys are the user's name.** The gateway follows S3 rules (rag-store
`174c99a`), so `core/object_keys.py` keeps the filename verbatim — no encoding,
and the MinIO console shows what was uploaded. It owns the two constraints that
remain: the leaf cannot escape `documents/<doc_id>/`, and it is trimmed to
MinIO's 255-**byte** per-segment ceiling (which the gateway does not check; it
reports the overrun as "unsupported characters"). A key is not a URL — MCP
passes it verbatim, so percent-encoding here would store `%E6%8A%A5…` literally.
Never build `documents/<id>/<name>` by hand.

**A write establishes its bucket.** The gateway stopped creating buckets as a
side effect of a write (`5350537`), so `adapters/direct/objects.py` and
`adapters/store/objects.py` both ensure the bucket before every put. Not cached
per process: a bucket removed between two writes would otherwise stay in the
cache and every later write would 404.

**Storage crosses a process boundary.** The gateway serves bearer tokens and an
unencrypted consent form, so remote access needs a TLS-terminating reverse proxy
in front (`RAG_STORE_AUTH_MODE=oauth` plus an explicit public-bind opt-in). The
workbench reads
`RAG_STORE_PUBLIC_URL` (or host/port), `RAG_STORE_AUTH_MODE`,
`RAG_STORE_DEV_TOKEN` and `RAG_STORE_MAX_INLINE_KB` from its own `.env`; those
values must match the gateway's (the names are the gateway's own).

**The gateway no longer shares the workbench's database.** Its audit log and
OAuth store live beside each other inside the gateway's own
`RAG_STORE_AUDIT_DATABASE` directory (`audit.sqlite3` and `oauth.sqlite3`), and
this repository's `data/usage.sqlite3` is the workbench's own ledger.

**The WebUI is React + TypeScript, built by Vite.** `webui/src/api/client.ts` is
the only module that calls `fetch`: every call resolves to a parsed body or throws
`ApiError`, and downloads bypass JSON parsing. `endpoints.ts` has one function per
endpoint — components never build URLs. Server data lives in react-query; only
theme and toasts are global (zustand). `webui/dist/` is git-ignored and mounted at
`/`; without a build `/` answers 503 with the build command, and unknown
`/api/*` paths must stay 404 rather than return the HTML shell. Model output is
rendered with `react-markdown` + `rehype-sanitize` — never `innerHTML`.

`webui/` is the only UI. When serving the build it also has to keep client-side
routes working (the SPA fallback) without swallowing unknown `/api/*` paths —
`tests/test_web_ui.py` pins that seam and cross-checks every URL in
`endpoints.ts` against the OpenAPI document.

## Configuration

`.env` (git-ignored) is the source of truth; `.env.example` is the template and
must be updated whenever a knob is added. Key groups: server (HOST/PORT/CORS),
models (`CHAT_MODEL`, `EMBEDDING_MODEL`, `MODELS`), chunking, storage (Milvus /
MinIO), gateway connection (`STORAGE_BACKEND`, `PORT_BACKENDS`,
`RAG_STORE_PUBLIC_URL`,
`RAG_STORE_GATEWAY_HOST`/`RAG_STORE_GATEWAY_PORT`, `RAG_STORE_AUTH_MODE`,
`RAG_STORE_DEV_TOKEN`, `RAG_STORE_CLIENT_ID`, `RAG_STORE_CA_CERT`,
`RAG_STORE_TOKEN_FILE`, `RAG_STORE_MAX_INLINE_KB`), LightRAG (`LIGHTRAG_VECTOR_STORAGE`,
`LIGHTRAG_WORKSPACE`, `LIGHTRAG_CHUNK_TOKEN_SIZE`, `MINIO_BUCKET_LIGHTRAG`,
`DEFAULT_ENGINE`, `LIGHTRAG_ENGINE_POOL_SIZE`), the split/ingest pipeline
(`STAGING_DIR`, `AI_CHUNK_*`, `QA_*`).

The split, AI-chunking, QA, MinerU and ingest-default values are also editable at
runtime through `/api/settings/<group>` (`routes/settings.py` owns the group
table, the ranges and the coercion). A value written there overrides `.env`
without a restart; deleting the group restores the defaults. Add a knob to the
group table *and* `.env.example` in the same change.

The gateway's own settings (`MCP_PUBLIC_URL`, `MCP_DEV_SCOPES`,
`MCP_ADMIN_PASSWORD`, `MCP_AUDIT_DATABASE`, storage endpoints) belong to its
repository's `.env`.

`MODELS` lists what the picker offers; the configured `CHAT_MODEL` /
`EMBEDDING_MODEL` are always added back to it, because a default missing from
`MODELS` would make the selectors reject the model the app itself uses.

## Code style

- Python 3.12, type annotations, dataclasses for state.
- English for code comments, log messages and commit messages. User-facing
  strings in the WebUI/API may be Chinese; `README.md` and `README.en.md` are
  both maintained.
- `from rag_workbench...`-style absolute imports; never `agent_test.rag.*`.
- Use `logging`, not `print`.
- Async in the FastAPI layer; blocking storage calls go through
  `asyncio.to_thread` or the engine's own loop.

## Testing

- Tests live under `tests/`, grouped by the plane they exercise — `control/`,
  `split/`, `ingest/`, `storage/` — so a change to one plane need not rerun the
  rest. `tests/README.md` maps a change to the groups it needs. A test must not
  import a module from another group; shared helpers go in `tests/support.py`.
  Add a regression pin for every bug fix; extend an existing test before adding
  a new one. The full suite is still the gate for a change spanning planes.
- Prefer contract tests with fakes over live services. The LightRAG suite stubs
  LightRAG, and the gateway-client tests stub the MCP session, so no Milvus or
  MinIO is needed. The gateway's own suites live in the `rag-store` repository.
- A change to a storage client, the model bridge or the gateway is verified live
  once by hand; the suite pins the contract, not the provider.
- Every test must assert an observable outcome and must be able to fail.
- New endpoints get a contract test in `tests/test_split_ingest_routes.py` and an
  entry in the pinned surface list in `tests/test_api_surface.py`.
- Frontend tests live beside the code (`webui/src/**/*.test.ts`); the fetch
  boundary is pinned in `webui/src/test/client.test.ts`.

## Git

- Commit messages in English, conventional prefix (`feat:`, `fix:`, `refactor:`,
  `docs:`, `test:`, `chore:`).
- `.env` and everything it holds are **never** committed. `data/`, `logs/`,
  `*.sqlite3`, `*.log` and `.venv/` are git-ignored. `LightRAG/` **is** committed
  (trimmed, MIT — see `LightRAG/VENDOR.md`).
- Push only when asked.
