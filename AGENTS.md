# Repository Guidelines

## Project Overview

rag-workbench is a single-user RAG workbench: it converts documents, indexes them,
and answers questions over them. **LightRAG** is the only engine — a document is
indexed into its graph + vector stores (chunk → LLM entity/relation extraction →
graph + vectors). The workbench's own chunk store (character chunker → embed →
`MILVUS_COLLECTION`) was retired: it duplicated a write LightRAG already makes,
and the two disagreed about which storage switches they honoured.

Storage (Milvus, MinIO, Neo4j) is reached through a **storage port layer**, backed
either by rag-store — a separate service in its own repository (`rag-store`,
checked out beside this one) — or by the SDKs directly. This repository never
imports that package: it holds only the adapters
(`rag_storage/adapters/{store,direct}/`) and the connection settings.

## Layout

Five Python packages in one uv workspace, each with its own `pyproject.toml`,
plus an npm workspace with three apps and one shared library.

```
app.py                 thin launcher: re-exports the control app for `uvicorn app:app`
rag_core/              contracts and the storage-free shared layer (imports no sibling)
  config.py            environment settings (relative paths resolve against the project root)
  paths.py             PROJECT_ROOT / WEBUI_*_DIST / DATA_DIR / LOGS_DIR / ENV_FILE
  logging_config.py    logging setup
  ledger.py            the schema every process's ledger shares (+ configure/init_db)
  usage_store.py       the SQLite ledger's reads and writes (usage, jobs, settings, docs)
  usage_scope.py       the Token-domain ContextVar (split / ingest / chat / other)
  runtime_settings.py  knob resolution: app_settings > .env
  model_registry.py    model list, calls and accounting
  engines.py           engine -> storage names (LightRAG is the only engine)
  object_keys.py       reversible key naming; the user's filename is kept verbatim
  lightrag_runtime.py  imports the vendored LightRAG tree
  shared/              settings.py (RunSettings snapshot), chunks.py, staging.py
  parsing/             document_parser (unified schema), mineru_client, convert (routing)
  chunkers/            char.py, token.py, units.py, document.py
  proxy/client.py      ServiceClient + split_client / ingest_client
  zip_headers.py       the RFC 5987 download header, shared by two processes
  webui.py             SPA hosting: `<head>` API-base injection, /assets, CORS
  vendor/tiktoken/     the two tiktoken encodings (offline; see its README)
rag_storage/           the storage port layer
  ports/               the four interfaces, their data classes and the shared validation
  adapters/store/      rag-store `/v1` adapters (client, token store, authorize,
                       objects, vectors, graphs)
  adapters/direct/     Milvus / MinIO / Neo4j SDKs, plus the local JSON KV
  runtime/             the one place that decides which adapter backs each port
  audit/storage_ops.py the per-operation record both backends write
  object_store.py      byte read/write that establishes its bucket
  settings_store.py    runtime overrides + probes for the Milvus / MinIO endpoints
rag_split/             the split and conversion service (:8101, two tabs)
  app.py __main__.py   FastAPI assembly + `python -m rag_split`
  routes.py            /v1 split, staging, QA, settings and config routes
  conversions_routes.py /v1/conversions*
  conversions.py       conversion execution and its records
  artifacts.py         conversion artifacts: local first, MinIO mirror when SPLIT_MINIO_ENABLED
  split.py             parse -> chunk -> stage -> this service's documents row
  ai_chunking.py       anchor-based semantic splitter
  qa.py                question/answer pairs
  chunking.py          the split side's entry to both chunkers
  jobs.py              the job pool and its progress rows
  settings.py          chunking / ai-chunking / qa / mineru / split-model
  http.py              zip responses (re-exports rag_core.zip_headers)
rag_ingest/            the ingest service (:8102)
  app.py __main__.py   FastAPI assembly + `python -m rag_ingest`
  routes.py            /v1 documents, jobs, targets, query, graph, settings, usage
  ingest.py            targets -> profile, dispatch to a strategy, this service's rows
  jobs.py              the job pool and its progress rows
  prefetch.py          handoff-package verification (contract + tests kept)
  settings.py          ingest / ingest-model
  strategies/          base (protocol + request), registry, lightrag_graph,
                       engine_cache
  lightrag/            bridge, engine (one event-loop thread), ingest (pre-chunked C)
rag_workbench/         the control plane (same name, smaller contents)
  api/app.py           assembly: system / chat / graph / jobs / usage / services + base SPA
  api/routes/          jobs, system, usage, services, chat, graph
  api/services.py      registry of the two child processes (start / stop / status)
  api/runtime.py       health cache, logger, shutdown
  api/model_guard.py   model-selection validation
  proxy/jobs.py        /api/jobs fan-out and merge
webui/                 npm workspace: ["shared", "base", "split", "ingest"]
  shared/              @rag-workbench/ui: client.ts (the only fetch boundary), ui.tsx,
                       microapp.ts, types.ts, tokens.css + app.css
  base/                the control plane's SPA (dev 5173), served at `/` by rag_workbench
  split/               the split micro-app (dev 5181), served at `/` by rag_split
  ingest/              the ingest micro-app (dev 5182), served at `/` by rag_ingest
tests/
LightRAG/              vendored trimmed LightRAG (MIT), imported from sys.path at runtime
```

The root `pyproject.toml` declares the `rag-workbench` package and the four
console scripts (`rag-workbench`, `rag-split`, `rag-ingest`,
`rag-store-authorize`); the workspace
members are `rag_core`, `rag_storage`, `rag_split`, `rag_ingest`. The control
plane depends on `rag-core` and `rag-storage` only — never on the two planes,
which it reaches over HTTP. `tests/control/test_layout.py` asserts the arrow
diagram with an AST scan.

```
rag_workbench -> rag_core, rag_storage
rag_split     -> rag_core (+ rag_storage only in artifacts.py)
rag_ingest    -> rag_core, rag_storage
rag_storage   -> rag_core
rag_core      -> none
```

The storage gateway and its tests live in the sibling `rag-store` repository
(its own `.env`, `pyproject.toml`, and `mcp-gateway` entry point).

## Commands

The virtualenv is `.venv` in the project root. It has **no pip**; install with
`uv pip install --python .venv/bin/python ...`. Run Python as `.venv/bin/python`.

```bash
.venv/bin/python -m pytest tests -q          # full suite (~3 min)
.venv/bin/python -m pytest tests/control -q  # one group (see tests/README.md)
.venv/bin/python -m pytest tests/control/test_x.py -q   # one file
.venv/bin/python app.py                       # control plane, :PORT (1579 in .env.example)
.venv/bin/python -m uvicorn rag_workbench.api.app:app --reload   # same app, dev server
.venv/bin/python -m rag_split                 # rag-split, :8101  (`rag-split` after install)
.venv/bin/python -m rag_ingest                # rag-ingest, :8102 (`rag-ingest` after install)
.venv/bin/rag-store-authorize                 # one-off oauth against the gateway (device grant)
```

**Sync with `uv sync --all-packages --all-extras --inexact`, never bare
`uv sync`.** A bare sync prunes the workspace members and every out-of-band
install, and the next test run fails: `pytest`/`tiktoken`/`lightrag-hku` come
from outside the lock, and `--all-packages` is what keeps `rag_split` and
`rag_ingest` installed (the root package deliberately does not depend on them,
so the dependency arrow stays honest). `--inexact` keeps packages uv does not
manage. `--all-extras` brings the `dev` extra.

```
uv sync --all-packages --all-extras --inexact
```

LightRAG is not a dependency: `rag_core/lightrag_runtime.py` imports it from the
vendored `LightRAG/` tree checked into this repository (an installed `lightrag`
package wins if present). It is a trimmed MIT copy — see `LightRAG/VENDOR.md`
for what was removed and the keep-list to apply when re-syncing upstream.

The token chunker needs a tiktoken encoding, which LightRAG would otherwise
download from OpenAI's blob storage on first use. The two encodings are checked
in at `rag_core/vendor/tiktoken/` under tiktoken's own cache keys (sha1 of
the URL, not the upstream names) and adopted by
`rag_core/chunkers/token.py:use_vendored_tokenizer_cache()`; an explicit
`TIKTOKEN_CACHE_DIR` wins. `tests/conftest.py` refuses to start the suite when
they are missing or corrupt, because otherwise every chunking test blocks on a
DNS lookup that cannot succeed. See `rag_core/vendor/tiktoken/README.md`.

Frontend (needs Node 20+):

```bash
cd webui && npm install
npm run dev        # the base shell, 5173, /api proxied to 127.0.0.1:8000
npm run build      # builds all three: base, then split, then ingest
npm run build -w split     # one app (`-w ingest` likewise)
npm test           # vitest over the whole workspace
```

Each app builds into its own `dist/` (`webui/{base,split,ingest}/dist`), which
its service mounts at `/` on the next start. A service without a build answers
503 from `/` and names that app's build command.

The storage gateway is started from its own checkout (`cd ../rag-store`, then
`.venv/bin/python -m rag_store.gateway.main` or `rag-store`). This client speaks
its REST `/v1` surface, which is on by default; the MCP mounts are not used.
With `STORAGE_BACKEND=store` (the default) it must be running before an upload;
`STORAGE_BACKEND=direct`, or a `PORT_BACKENDS` override for one port, falls back
to the Milvus / MinIO / Neo4j SDKs.

## Architecture notes

**One switch picks the backend; the service layer never knows which.** Storage
is reached through four ports in `rag_storage/ports/` (objects, vectors,
graphs, kv) and `rag_storage/runtime/__init__.py` is the only module that
reads `STORAGE_BACKEND` / `PORT_BACKENDS`. `rag_storage/adapters/direct/` talks
to the SDKs, `rag_storage/adapters/store/` talks to rag-store's `/v1`, and both
must pass `tests/storage/test_port_equivalence.py` — including the message an
illegal input produces. Never branch on the backend below `runtime/`:
`tests/storage/test_storage_runtime.py` asserts `storage_mode()` appears nowhere
else. Validation lives in `rag_storage/ports/validate.py`, so a bad collection
name is refused before either backend sees it, and
`rag_storage/audit/storage_ops.py` records every write so the direct path stays
comparable with the gateway's own audit log.

**One engine, one model layer.** `rag_ingest/lightrag/bridge.py` adapts
`rag_core.model_registry` to LightRAG's `llm_model_func` / `EmbeddingFunc`
contracts, so model selection and token accounting stay single-sourced. LightRAG
names its Milvus collections `<workspace>_<namespace>_<model>_<dim>d` and is
therefore the only writer of the chunk vector store.

**LightRAG's storages are the SDK ones, for now.** `LIGHTRAG_VECTOR_STORAGE` /
`LIGHTRAG_GRAPH_STORAGE` select `MilvusVectorDBStorage` / `Neo4JStorage`, so
LightRAG's vectors and graph do not pass through the store port layer. Backing
them with rag-store's `/v1` needs collection-level custom columns, delete-rows-by-
filter, vectors on read-back and batch node/edge reads; the gateway has none of
them (2026-12-21; 记录见 rag-store 仓库的
`RAG-WORKBENCH-API-FEEDBACK.md`). The self-contained client
that will talk to it — `LightRAG/lightrag/kg/rest_store_client.py`, inside the
vendored tree so it never imports this package — is written and tested; the
storages above it wait on the store. This is the one place the write path and the
read path differ: reads (the graph page, the graph workspace list) go through the
port, the index write stays on LightRAG's SDK storages.

**The graph page reads the graph port, not the engine.** `rag_ingest`'s
`/v1/graph/*` handlers call `runtime().graphs()` — the same `GraphPort` every
other storage read uses — rather than `LightRAGEngine.popular_labels/graph`.
Reading through the engine could only ever see the deployment's own namespace
and tied the page to LightRAG's Pydantic objects; the port knows the gateway's
contract (a `?workspace=` on every read, the query-parameter form for entity ids
containing `/`, `order=degree`) and both backends answer the same canvas shape
`{nodes:[{id,label,type,properties}], edges:[{id,source,target,description,
keywords,weight}], truncated}`. The port carries the workspace it was built for,
and `with_workspace()` returns a **copy** for the page's selector: the runtime
holds one adapter and two concurrent requests may name different namespaces, so
rebinding it in place would let each read the other's. `whole_graph()` is
「全图」: the store has no unbounded subgraph on purpose, so it pages the node and
edge listings. `STORAGE_BACKEND=store` therefore also serves the graph page,
while LightRAG's own index writes stay on the SDK storages above — the two are
separate paths over the same Neo4j, which is why the page needs the selector.

**One engine, one storage map.** `rag_core/engines.py` owns the engine →
storage map: LightRAG writes `MINIO_BUCKET_LIGHTRAG` + its own Milvus collections
+ Neo4j. `ENGINES` holds one entry, and a stale caller that sends `native` is
mapped onto `lightrag` by `normalize_engine()` rather than refused — the storage
it named is no longer written or read. Ingest chooses what to write from the
job's *profile* (the three target switches), retrieval always answers from
LightRAG (`/v1/query` has no second branch), and delete re-opens the engine named
by the `ingest_profile` on the document row. Workbench chunk sizes are tokens,
because LightRAG's are; the character chunker survives only for `content_hash`
and `rag_core.chunkers.document`'s dispatch, and no engine selects it.

**Chunking is a step of its own.** `rag_core/chunkers/` holds the splitters:
`token.py` is LightRAG's own `chunking_by_fixed_token` (with its
`TiktokenTokenizer` and its pre-chunk text normalisation) and is the one the
pipeline uses; `char.py` keeps only `content_hash` and a character splitter that
`document.py` can still dispatch to but no engine selects; `units.py` says which
unit a chunker measures in. They live in the contract layer because both planes
need the same slices. Never re-implement the token chunker — a lookalike
tokenizer would make the downloaded slices differ from the indexed ones.

**The AI splitter returns positions, not text.** `rag_split/ai_chunking.py` asks
the model for verbatim anchors and locates them with `str.find` in the original,
so model-generated text can never enter the index. An anchor that cannot be
found is dropped and counted (`manifest.dropped_anchors`), never guessed; a
failed window falls back to fixed splitting only when `AI_CHUNK_FALLBACK_FIXED`
allows it.

**One chunk-set layout exists.** The legacy upload path's MinIO chunk-set package
(`chunksets.py`) was retired with the control plane's `documents` table.
`rag_core/shared/staging.py` is the only layout now: the four artifacts under
`data/staging/<doc_id>/`, plus `artifacts.json` with per-file digests, which
`build_handoff_zip()` also ships in the `chunkset.zip` download. The two planes
share one filesystem, so nothing verifies those digests on the real ingest path;
`rag_ingest/prefetch.py:verify_zip` is kept as the handoff contract (and exercised
by `tests/ingest/test_handoff_package.py`) for a deployment where the package
actually crosses a host boundary.

**Split and ingest are separate steps, deliberately.** `rag_split/split.py` writes
`data/staging/<doc_id>/{chunks.jsonl,chunks.md,text.txt,manifest.json}` and the
original; splitting touches no storage, so it works while MinIO, Milvus and the
gateway are all down. `rag_ingest/ingest.py` then maps the three independent
switches (MinIO, Milvus, Neo4j) to one of two profiles — `full` (LightRAG's whole
index) or `archive` (MinIO only, no index) — and dispatches the write to one
registered strategy. There is no `vectors` or `graph` profile: the engine cache
builds one engine per workspace from `PROFILE_FULL`, so its storages are fixed at
construction and those two combinations were never built. A selection that ticks
only one of Milvus/Neo4j therefore gets `full` plus a warning saying the other
store is written too — LightRAG does not switch extraction off per run. Both
services use the same `jobs` / `job_items` / `job_steps` schema; never add a
second progress mechanism.

**A destination is a strategy, not a branch.** `rag_ingest/strategies/` holds the
`IndexStrategy` protocol and a registry; `lightrag_graph` is the only built-in and
writes LightRAG's index. The dispatcher (`rag_ingest/ingest.py`) looks a name up
from the profile (`strategy_for()` returns `"none"` for `archive` and
`"lightrag-graph"` for everything else) and hands it one `IndexRequest` — it names
no strategy. A new destination is a class plus one `register()` call,
and `tests/ingest/test_ingest_targets.py` proves it by registering a probe and
watching it run. Built-ins register at app startup and, idempotently, at
dispatch, because a direct caller has never run the lifespan hook.

**Three processes, one code tree, and no in-process fallback.** `rag_split`
(`python -m rag_split`, :8101) and `rag_ingest` (`python -m rag_ingest`, :8102)
are the only places splitting, ingest and the LightRAG engine run; the control
plane holds no engine of its own and reaches them over HTTP. There is no switch
that runs a plane inside the control process: a mode that could do so would let
two places own one engine's working directory, and it would make the suite pass
on a path no deployment uses. Each service owns its ledger (`data/split.sqlite3`,
`data/ingest.sqlite3`) and the documents it writes there; the control plane owns
`usage.sqlite3` and the browser contract. `/api/chat`'s retrieval branch,
`/api/lightrag/status` and `/api/graph/*` are HTTP forwards to `rag-ingest`'s
`/v1` — a second engine built here would be a second working directory for the
same namespace, and a second set of storage connections for the graph. The graph
forwards carry the page's optional `workspace` and, when it is absent, leave the
field out of the body entirely so the service's own defaulting stays the only
place that decides. `/api/jobs` merges the two services' ledgers and this process's
own; a service that did not answer is named in `X-Unavailable-Services`, and the
pages that list jobs render that as a non-blocking notice rather than an empty
page. `/api/health` gives the two planes a row each, probed with its own short
timeout instead of the 30-minute ingest call timeout. `/api/graph/*` gets a
two-minute ceiling, not a warm-read one: the first graph call after `rag-ingest`
starts also constructs the engine (~30s measured), and a 30s cap turned the
graph page's first load into a guaranteed 504.

**The control plane can start the services, but still owns nothing in them.**
`rag_workbench/api/services.py` keeps a registry of the children it spawned: it
runs `python -m rag_split.app` / `python -m rag_ingest.app` in a new session,
records the PIDs in `data/services.json`, and takes an `flock` on
`data/services.lock`, so a second control plane reports a conflict instead of
racing the first. Three states stay distinct — `running` (a child of this
process), `external` (something answers on the port that this process did not
start: observed, never adopted, never stopped) and `stopped`. It talks to a
service only through `/v1/healthz` and `/v1/jobs`; it never reads or writes a
ledger, a job row or a setting. A stop with jobs in flight is refused (409
carrying the count) unless forced, because the service's own shutdown cancels
them. `AUTO_START_SERVICES` (default true) makes the lifespan bring both up, so
one terminal is enough; the suite pins it false in `tests/conftest.py` before
`config` is imported, so no test spawns a child. The two autostart threads share
one `flock` fd, so `acquire()` also takes a thread mutex: without it the slower
thread lost the non-blocking probe and reported "another control plane is
managing the services" about its own process, leaving that service stopped.

**A service's bind address is its own.** `bind_host()` in each service's `app.py`
is `SPLIT_HOST` / `INGEST_HOST`, else `127.0.0.1` — deliberately **not** `HOST`.
`HOST` is the control plane's public address, and the control plane dials the
services at `SPLIT_SERVICE_URL` / `INGEST_SERVICE_URL` (the loopback). Making the
services follow `HOST` put them on the LAN address while the control plane kept
calling `127.0.0.1`: the processes were running and every probe said
"unreachable", so `/api/services` reported `stopped`, the job list said the
services were disconnected, and the micro-apps rendered blank. A LAN deployment
sets `SPLIT_HOST=0.0.0.0`/`INGEST_HOST=0.0.0.0` and opens 8101/8102 — the
services have no authentication of their own, so that exposure is a deliberate
act. `SERVICE_TOKEN` is a guard rail on top, not an authentication system:
`install_service_token()` (`rag_core/webui.py`) makes both services answer 401 to
a tokenless request when it is set (`/v1/healthz` is exempt so a probe can still
tell "refused" from "not running"), and an **empty** token leaves them open, which
is what keeps the loopback default working without configuration.

**Three frontends, one shell that embeds the other two.** `webui/base` is the
control plane's SPA at `/`; `webui/split` and `webui/ingest` are served at `/` by
their own services and loaded by the base through
`<micro-app name=... iframe router-mode="pure">`. Inside the sandbox the child's
`location.origin` is the *base's*, so each service injects its own address as
`window.__API_BASE__` into the `index.html` it serves (`rag_core/webui.py`), and
`client.ts` prefixes every request with it. A relative `/v1/...` would otherwise
reach the control plane. The base injects `""` (same origin). CORS on all three
comes from `WEBUI_BASE_ORIGIN`. Each app builds to its own `dist/`; with the
control plane down, `:8101` and `:8102` are still complete pages.

**A page's settings belong to the process that serves it.** The split page's
groups (`chunking`, `ai-chunking`, `qa`, `mineru`, `split-model`) live in
`rag_split/settings.py` and `split.sqlite3`; the ingest page's (`ingest`,
`ingest-model`) live in `rag_ingest/settings.py` and `ingest.sqlite3`. The ingest
page presents only `ingest-model`'s `chat_model`/`embedding_model`: the `ingest`
group stays in the backend table unshown because the page's per-job target inputs
are the values a write actually uses, and `engine` has no selector because
LightRAG is the only engine — it is still stored, validated and recorded on the
job, and every accepted value (`lightrag`, a legacy `native`) resolves to
`lightrag`. The control plane keeps only its own model selection
(`/api/settings/models`) and the storage endpoints. The embedding model and the
resulting collection name are the ingest service's, because it is the process
that calls the embedder and names the LightRAG collection; the model is recorded
on the document row, and the collection name embeds the model and its dimension,
so changing the model points both write and read at a new, empty collection
rather than a stale one with the wrong embedding space.

**Public addresses follow the bind address.** `_public_url()` / `_control_url()` in
`rag_core/config.py` derive a browser-facing URL from `HOST` (falling back to the
loopback when `HOST` is a wildcard). It supplies `SPLIT_PUBLIC_URL` /
`INGEST_PUBLIC_URL` (what each micro-app injects as `window.__API_BASE__`) and the
`WEBUI_BASE_ORIGIN` default (the CORS allow-list). One wildcard `HOST`
cannot leave three different ideas of the host behind, and a workbench bound to a
LAN address is never advertised at the loopback.

**The planes only point downward.** `rag_core/shared/` holds what both planes
agree on — the `RunSettings` snapshot, `Chunk` and its renderers, the staging
store. `rag_split/` produces the artifact, `rag_ingest/` consumes it, and neither
imports the other. The handoff types live in `rag_core` for exactly that reason:
a shared format imported from `rag_split` would make ingest depend on the
splitter. `tests/control/test_layout.py` asserts every direction statically,
including that `rag_split` names `rag_storage` in `artifacts.py` only.

**A task runs on a snapshot.** `rag_core.shared.settings.RunSettings.snapshot()`
reads each UI-editable knob once, at submit time, and the job carries that object.
A run that resolved per call would change token size halfway through if the
settings page were saved mid-job. `None` at a service boundary means "take one
now", so an older caller is unaffected. Deployment values (endpoints,
credentials) are deliberately absent: they are not editable from the UI and every
process reads the same `.env`.

**Engine construction is serialised.** LightRAG reads `MILVUS_DB_NAME`,
`NEO4J_DATABASE`, `MILVUS_WORKSPACE` and `NEO4J_WORKSPACE` while *constructing*
storages, so `rag_ingest/strategies/engine_cache.EngineCache` holds one global
lock across set-env → construct → restore. It keys engines by `(milvus_database,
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
storages are bound to the resolved Milvus database and workspace. `rag_ingest.ingest`
owns the pool, and `rag_ingest/lightrag/engine.get_engine()` delegates to
`ingest.query_engine()`; never construct a `LightRAGEngine` for queries outside
the pool. The pre-chunked insert and the read both run inside `rag_ingest`, so
the control plane's forwards reach that one instance. The pool key uses
`Targets.resolved_*`, so an unsanitised `MILVUS_DATABASE` (e.g.
`apptest-database`) cannot yield two engines.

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
`174c99a`), so `rag_core/object_keys.py` keeps the filename verbatim — no encoding,
and the MinIO console shows what was uploaded. It owns the two constraints that
remain: the leaf cannot escape `documents/<doc_id>/`, and it is trimmed to
MinIO's 255-**byte** per-segment ceiling (which the gateway does not check; it
reports the overrun as "unsupported characters"). A key is not a URL — MCP
passes it verbatim, so percent-encoding here would store `%E6%8A%A5…` literally.
Never build `documents/<id>/<name>` by hand.

**A write establishes its bucket.** The gateway stopped creating buckets as a
side effect of a write (`5350537`), so `rag_storage/adapters/direct/objects.py`
and `rag_storage/adapters/store/objects.py` both ensure the bucket before every
put. Not cached per process: a bucket removed between two writes would otherwise
stay in the cache and every later write would 404.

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
this repository's `data/usage.sqlite3` is the control plane's own ledger.

**The WebUI is React + TypeScript, built by Vite, in four npm packages.**
`webui/shared/src/client.ts` is the only module that calls `fetch`: every call
resolves to a parsed body or throws `ApiError`, downloads bypass JSON parsing,
and the URL is prefixed with `window.__API_BASE__`. Each app's
`webui/<app>/src/api/endpoints.ts` has one function per endpoint — components
never build URLs. Server data lives in react-query; only theme and toasts are global
(zustand). `webui/*/dist/` is git-ignored and mounted at `/` by its service;
without a build `/` answers 503 with that app's build command, and unknown
`/api/*` (control) or `/v1/*` (services) paths must stay 404 rather than return
the HTML shell. Model output is rendered with `react-markdown` +
`rehype-sanitize` — never `innerHTML`.

`webui/` is the only UI. `tests/control/test_web_ui.py` pins the served-UI seam
and cross-checks each app's `endpoints.ts` against the OpenAPI document of the
process that serves it.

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
(`STAGING_DIR`, `AI_CHUNK_*`, `QA_*`, `SPLIT_MINIO_ENABLED`), and the service /
frontend split (`SPLIT_SERVICE_URL`, `INGEST_SERVICE_URL`, `SPLIT_PUBLIC_URL`,
`INGEST_PUBLIC_URL`, `WEBUI_BASE_ORIGIN`, `AUTO_START_SERVICES`,
`SPLIT_HOST`/`INGEST_HOST`, `SERVICE_*`, `SPLIT_LEDGER`, `INGEST_LEDGER`).

`SPLIT_PUBLIC_URL` / `INGEST_PUBLIC_URL` are the addresses the micro-apps are
told to call (`window.__API_BASE__`); empty derives them from `HOST` + 8101/8102,
so only a deployment reached at another address needs to set them. They are the
*public* address; `SPLIT_HOST` / `INGEST_HOST` are the *bind* address (empty =
`127.0.0.1`, and they do not follow `HOST`). A remote deployment needs both to
agree with how the browser reaches the service, plus 8101/8102 open.
`WEBUI_BASE_ORIGIN` is the origin(s) the base shell may be loaded from, for the
three apps' CORS; empty derives the control plane's own origin.

Each service's settings are editable at runtime through its own
`/v1/settings/<group>`: `rag_split/settings.py` owns `chunking`, `ai-chunking`,
`qa`, `mineru`, `split-model`; `rag_ingest/settings.py` owns `ingest` and
`ingest-model` (the latter includes `engine` and `embedding_model`).
`ingest-model`'s `engine` is stored, validated against `engines.ENGINES` and
recorded on the job and document rows, but it selects nothing: LightRAG is the
only engine, so `strategy_for(profile)` returns `"none"` for `archive` and
`"lightrag-graph"` otherwise, and the three target switches are what decide which
storages are written. A stored `native` (or an empty value) is normalised onto
`lightrag` rather than refused. The ingest page therefore shows only
`ingest-model`'s `chat_model` / `embedding_model`; the `ingest` group stays in the
backend table without a control, because the per-job target inputs are the real
values.
The group
table in each module holds the ranges and the coercion; a value written there
overrides `.env` without a restart, and deleting the group restores the
defaults. Add a knob to that group table *and* `.env.example` in the same
change. The control plane keeps only `/api/settings/models` and `/api/storage`.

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
- Absolute imports by package (`from rag_core...`, `from rag_workbench...`);
  never `agent_test.rag.*`.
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
- Mapping a package to its group: `rag_split` → `split/`, `rag_ingest` →
  `ingest/`, `rag_workbench` → `control/`; `rag_core` and `rag_storage` →
  `storage/` plus every group that uses them (a change to `shared/` or
  `config.py` is the full suite).
- `tests/control/test_layout.py` is the package-boundary gate: an AST scan of
  imports that asserts the arrow diagram (`rag_core` imports no sibling,
  `rag_storage` imports only `rag_core`, the control plane never imports a
  plane, the two planes never import each other, and `rag_split` names
  `rag_storage` in `artifacts.py` only). A new import that crosses the boundary
  fails there, not in review.
- Prefer contract tests with fakes over live services. The LightRAG suite stubs
  LightRAG, and the gateway-client tests stub the MCP session, so no Milvus or
  MinIO is needed. The gateway's own suites live in the `rag-store` repository.
- A change to a storage client, the model bridge or the gateway is verified live
  once by hand; the suite pins the contract, not the provider.
- Every test must assert an observable outcome and must be able to fail.
- New endpoints get a contract test in `tests/control/test_split_ingest_routes.py`
  and an entry in the pinned surface list — `tests/control/test_api_surface.py`
  for the control plane, `tests/split/test_split_surface.py` and
  `tests/ingest/test_ingest_surface.py` for the two services' `/v1`.
- Frontend tests live beside the code (`webui/**/*.test.ts(x)`), one run over
  the whole workspace (`webui/vitest.config.ts`); the fetch boundary is pinned
  in `webui/shared/src/client.test.ts`, and the shell's micro-app loading in
  `webui/base/src/microapps.test.tsx`.

## Git

- Commit messages in English, conventional prefix (`feat:`, `fix:`, `refactor:`,
  `docs:`, `test:`, `chore:`).
- `.env` and everything it holds are **never** committed. `data/`, `logs/`,
  `*.sqlite3`, `*.log` and `.venv/` are git-ignored. `LightRAG/` **is** committed
  (trimmed, MIT — see `LightRAG/VENDOR.md`).
- Push only when asked.
