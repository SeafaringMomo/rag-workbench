# rag-workbench — a document split and ingest workbench

A single-user RAG workbench that keeps parsing, splitting, indexing and
question answering as separate, individually repeatable steps — and can index
the same source text into either of two mutually exclusive retrieval engines:
the workbench's own **native** vector store, or a **LightRAG** graph index.

> Version `v0.2.0`. 中文文档: [README.md](README.md)

---

## 1. Design decisions

Moving a document from file to retrievable involves parsing, chunking and
indexing, which differ in change frequency and runtime cost: chunking
parameters require repeated tuning, ingestion depends on external storage
availability, and graph extraction costs substantially more than vector
writes. The steps are partitioned accordingly:

- **Split and ingest are separate steps.** Splitting writes only to a local
  staging area, without touching a database or the storage gateway; ingestion
  then selects the target stores. Tuning chunking triggers no reindex.
- **Two chunkers coexist.** Fixed token windows, or AI-assisted splitting in
  which the model returns boundary *positions* only, never text. A document
  can be split both ways and the results compared before choosing what to
  ingest.
- **Three stores, independently controlled.** MinIO (objects), Milvus
  (vectors) and Neo4j (graph) are orthogonal; graph extraction can be skipped
  per document.
- **Two engines, mutually exclusive.** A document is indexed by exactly one
  engine, which determines the chunking strategy and every storage location,
  so a document cannot diverge between two indexes.
- **A single storage selection point.** Business code references ports and
  never the backend; switching the storage path requires one environment
  variable.

## 2. Features

| Page | Function |
| --- | --- |
| Overview | Flow entry points, recent jobs, staging usage, model selection, service health, token summary |
| Split | Upload → parse → split; artifacts stay in `data/staging/<doc_id>/`. Chunk preview, ZIP download (three chunk formats + manifest + original + parse artifacts), optional Q&A pair generation, optional MinerU parsing |
| Ingest | Select staged documents, toggle MinIO / Milvus / Neo4j independently, choose bucket / Milvus database / workspace; per-document progress and errors |
| Knowledge graph | Entities by degree, fuzzy search, click-to-expand subgraph; force-directed canvas (sigma + graphology) |
| Q&A | Markdown rendering, multi-turn history, collapsible sources and entities, selectable retrieval mode |
| Conversion | Batch MinerU conversion to a unified JSON schema + Markdown, downloadable as ZIP |
| Token usage | Calls and tokens per model, counted per domain (split / ingest / chat) |
| Settings | Five editable groups (chunking, AI chunking, Q&A, MinerU, ingest defaults), no restart needed |

**Chunkers**

- **Fixed** — LightRAG's token window chunker; sizes are **tokens**, not
  characters.
- **AI-assisted** — the model reads one window of the original and returns a
  12–20 character verbatim anchor for each new section; the server locates it
  with `str.find` and cuts there. Model output does not enter the index; it
  determines positions only. An anchor that cannot be located is dropped and
  counted (`manifest.dropped_anchors`); no inference is attempted.

**Ingest combinations**

| MinIO | Milvus | Neo4j | profile | Result |
| :-: | :-: | :-: | --- | --- |
| ✓ | ✓ | ✓ | `full` | original + vectors + graph |
| ✓ | ✓ | | `vectors` | original + vectors, entity extraction skipped |
| ✓ | | ✓ | `graph` | original + graph, not vector-searchable |
| ✓ | | | `archive` | archive only, no index |
| | ✓ | ✓ | `full` | same, without copying the original |
| | ✓ | | `vectors` | same |
| | | ✓ | `graph` | same |
| | | | — | rejected (422) |

Ticking Neo4j calls the LLM once per chunk for entity extraction, an order of
magnitude more expensive than vectors alone. Appropriate for documents where
graph retrieval is worth the cost; not for bulk loading.

## 3. Architecture

```
  browser ─► ┌──────────────────────────────┐
             │ rag-workbench (control plane)  │
             │ api/routes/*, documents table  │
             │ proxies only, owns no engine   │
             └───────┬──────────────┬────────┘
                     │ /api/split/* │ /api/ingest/*, /api/chat, /api/graph/*
                     ▼              ▼
        ┌────────────────────┐  ┌──────────────────────────────┐
        │ rag-split :8101    │  │ rag-ingest :8102             │
        │ parse / split / QA │  │ strategies / LightRAG pool   │
        │ data/split.sqlite3 │  │ data/ingest.sqlite3          │
        │ data/staging/<id>/ │  │                              │
        │ touches no storage │  │      │                       │
        └────────────────────┘  └──────┼───────────────────────┘
                                       ▼
                               ┌───────────────┐
                               │  ports/       │  objects / vectors / graphs / kv
                               └───────┬───────┘
                                       ▼
                               ┌───────────────┐
                               │  runtime/     │  the only reader of STORAGE_BACKEND
                               └───────┬───────┘
                         ┌─────────┴─────────┐
                         ▼                   ▼
                  adapters/store/       adapters/direct/
                  (rag-store HTTP)      (Milvus / MinIO / Neo4j SDKs)
```

**Layering rules** (asserted by `tests/test_storage_runtime.py`):

- Services see the four ports and never branch on which backend serves them.
- `runtime/` is the only module reading `STORAGE_BACKEND` / `PORT_BACKENDS`.
- Input validation lives in `ports/validate.py`, so bad arguments are refused
  before either backend sees them.
- Every write records a `storage_ops` row, keeping the direct path comparable
  with the gateway's own audit log.

**Engine → storage map** (defined once, in `services/engines.py`):

| engine | Chunking | MinIO | Milvus | Graph |
| --- | --- | --- | --- | --- |
| `native` | workbench character chunker | `MINIO_BUCKET` | `MILVUS_COLLECTION` | none |
| `lightrag` | LightRAG token chunker | `MINIO_BUCKET_LIGHTRAG` | `<workspace>_chunks_<model>_<dim>d` etc. | Neo4j, label `<workspace>` |

Characters and tokens are not interchangeable, so the two parameter sets stay
separate.

**One LightRAG engine, and only in `rag-ingest`.** Its working directory holds
the document/entity KV shards and its storages are bound to the resolved Milvus
database and workspace, so writes and reads must reach the same instance — and
that instance lives only in the ingest service. The control plane's `/api/chat`,
`/api/graph/*` and `/api/lightrag/status` forward over `/v1`; they never build
an engine. `ingest.EnginePool` owns the pool and construction is serialised
because LightRAG reads environment variables while building storages.

## 4. Stack

| Layer | Choice |
| --- | --- |
| Backend | Python 3.12, FastAPI, Pydantic v2, uvicorn |
| Frontend | React 19, TypeScript, Vite; react-query, zustand; sigma + graphology; react-markdown + rehype-sanitize |
| Models | any OpenAI-compatible endpoint (`AI_BASE_URL`); chat and embedding both go through `core/model_registry` |
| Parsing | MinerU (remote, optional); MarkItDown fallback |
| Storage | Milvus, MinIO, Neo4j (optional) |
| Retrieval | native, or [LightRAG](https://github.com/HKUDS/LightRAG) (trimmed copy vendored, MIT) |
| Gateway | [rag-store](https://github.com/) — separate repo, called over HTTP `/v1`, never imported |
| Local state | SQLite (usage ledger, job progress, settings overrides, storage audit) |
| Tests | pytest, vitest |

LightRAG and the tiktoken vocabularies ship **inside the repository**, so no
extra checkout or download is needed.

## 5. Quick start

Requires Python 3.12, [uv](https://docs.astral.sh/uv/), and Node 20+ for the
frontend build.

```bash
uv sync
cp .env.example .env             # fill in AI_API_KEY and service addresses
```

Splitting and ingest are each their own process and the control plane only
proxies. **The control plane starts both of them** (`AUTO_START_SERVICES=true`
by default), so one command is enough:

```bash
.venv/bin/python app.py                             # control plane
```

The 服务 card on the Overview page shows each service and offers **start /
stop**. It only runs a process — nothing inside a service is changed. Stopping
one with jobs in flight asks first, because the stop cancels them.

You can still run them by hand in separate terminals (one code tree, one
`.venv`, one `.env`); the control plane detects a service started that way as
`external` and observes it without offering a stop button.

Open `http://127.0.0.1:8000` (see `HOST` / `PORT`), API docs at `/docs`.

The three processes reach each other through `.env`: `SPLIT_SERVICE_URL`,
`INGEST_SERVICE_URL`, and the `CONTROL_SERVICE_URL` the services call back on.
That default follows `HOST` / `PORT` (the loopback when bound to `0.0.0.0`), so
it usually needs no setting; if you set it, it must match where the control
plane really listens, or a finished split/ingest never updates its document row.
`SERVICE_TOKEN` is an optional loopback guard; empty means this host only.

**Storage** defaults to the rag-store gateway (`STORAGE_BACKEND=store`), so start
it first:

```bash
cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

Set `STORAGE_BACKEND=direct` to skip the gateway and use the SDKs, or move a
single port back, e.g. `PORT_BACKENDS=graphs:direct`.

**Why three processes.** Splitting stays available with every store down (it
touches none), and the LightRAG engine has exactly one owner (`rag-ingest`); the
control plane holds no engine and only proxies. There is no switch back into the
control process: such a mode would let two places own one engine's working
directory. All three must use the same LightRAG and tiktoken, or the downloaded
slices and the indexed slices disagree at their boundaries.

`/api/jobs` merges both services' ledgers with this process's own; when a
service is down the rest is still returned, with the missing one named in
`X-Unavailable-Services` and shown on the page as a non-blocking notice.
`/api/health` gives each service its own row, probed with a short timeout of
its own rather than the 30-minute ingest call timeout.

**LightRAG's vectors and graph still go straight to Milvus / Neo4j**
(`LIGHTRAG_VECTOR_STORAGE` / `LIGHTRAG_GRAPH_STORAGE`). The gateway capabilities
needed to move them behind rag-store's `/v1` — per-collection custom columns,
delete-rows-by-filter, vectors on read-back, batch node/edge reads — do not exist
yet; the live record is in
[`docs/RAG-STORE-API-FEEDBACK.md`](docs/RAG-STORE-API-FEEDBACK.md).

**With rag-store in oauth mode**, authorize once (device code, approved in a
browser — no callback server needed). The script is not part of this repository:
authorizing a gateway is the store's own concern, so it lives in the sibling
`create-oauth/` directory:

```bash
cd ../create-oauth && python3 store_authorize.py
```

It reads this repository's `.env` for the gateway URL and CA. Tokens land in
`RAG_STORE_TOKEN_FILE` (default `data/store-tokens.json`, mode
0600) and refresh automatically.

**Frontend**

```bash
cd webui
npm install
npm run dev      # 5173, /api proxied to 8000
npm run build    # emits dist/, served by FastAPI on next start
npm test         # vitest
```

Without a build, `/` answers 503 with the build command; unknown `/api/*` paths
stay 404 rather than falling back to the HTML shell.

**Offline deployment**: LightRAG and the tiktoken files are in-tree, so the
folder can be packaged and moved. Recreate `.venv` with
`uv venv --relocatable --python 3.12` first (see §8).

## 6. Configuration

`.env` (never committed) is the source of truth; `.env.example` is the template.

| Group | Keys |
| --- | --- |
| Server | `HOST`, `PORT`, `CORS_ORIGINS` |
| Models | `AI_BASE_URL`, `AI_API_KEY`, `CHAT_MODEL`, `EMBEDDING_MODEL`, `MODELS` |
| Chunking | `CHUNK_SIZE`, `CHUNK_OVERLAP`, `LIGHTRAG_CHUNK_TOKEN_SIZE`, `AI_CHUNK_*`, `QA_*` |
| Storage | `MILVUS_URI`, `MINIO_ENDPOINT`, `NEO4J_URI`, buckets and collections |
| Storage access | `STORAGE_BACKEND`, `PORT_BACKENDS`, `RAG_STORE_*` |
| Service split | `SPLIT_SERVICE_URL`, `INGEST_SERVICE_URL`, `CONTROL_SERVICE_URL`, `AUTO_START_SERVICES`, `SERVICE_START_TIMEOUT`, `SERVICE_STOP_TIMEOUT`, `SERVICE_TOKEN`, `SERVICE_CALL_TIMEOUT`, `STALE_TASK_SECONDS`, `SPLIT_LEDGER`, `INGEST_LEDGER` |
| LightRAG | `LIGHTRAG_VECTOR_STORAGE`, `LIGHTRAG_GRAPH_STORAGE`, `LIGHTRAG_WORKSPACE`, `DEFAULT_ENGINE` |
| Pipeline | `STAGING_DIR`, `MINERU_URL` |

Five groups are also editable at runtime through `/api/settings/<group>`: the
change takes effect immediately and does not modify `.env`; deleting a group
restores the defaults.

## 7. Data egress

The workbench sends data to four kinds of external service: the model endpoint,
MinerU, the storage gateway (or directly connected databases), and, for entity
extraction, the same model endpoint again. The data each receives, the
configuration that controls it, and the traffic that does not pass through the
workbench are documented in **[`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md)**
(Chinese).

Summary:

- Model endpoints receive **source fragments** (AI-split windows, Q&A slices,
  graph-extraction slices).
- MinerU receives **the whole original file**.
- The gateway receives split artifacts and vectors; **LightRAG's vectors and
  graph do not pass through the gateway** and connect to the databases directly.
- Objects above the inline ceiling are read through a presigned URL, so the
  bytes transfer between this process and MinIO outside the gateway's audit; the
  workbench records its own `storage_ops` row.

## 8. Layout

```
app.py                 thin launcher so `uvicorn app:app` keeps working
rag_workbench/
  config.py            environment settings (relative paths resolve to the project root)
  paths.py             project root / webui / data / logs / tiktoken cache
  core/                model_registry, usage_store, settings_store, object_keys
  parsing/             document_parser (unified schema), mineru_client
  shared/              the two planes' contract: settings (RunSettings snapshot),
                       chunks (Chunk + renderers), staging
  split_plane/         document -> slices: split, ai_chunking, qa, chunking,
                       chunksets, jobs (rag-split runner), routes (/v1)
  ingest_plane/        slices -> index -> answers: ingest (strategy dispatch),
                       chat, jobs (rag-ingest runner), routes (/v1)
  strategies/          index destinations: protocol + registry, char_chunk,
                       lightrag_graph, engine_cache
  services/            conversion and engine plumbing: documents, conversions,
                       embedding, engines, lightrag_runtime / bridge / engine / ingest
  ports/               four storage interfaces, data classes, shared validation
  runtime/             the single place that selects a backend per port
  adapters/store/      rag-store `/v1` adapters
  adapters/direct/     SDK adapters + local JSON KV
  audit/               storage_ops, one shape for both backends
  apps/                the two service entry points: split_app (:8101), ingest_app (:8102)
  api/                 app assembly + routes/ by domain (proxies, runs no plane)
  proxy/               the control plane's clients for the services + /api/jobs merge
  vendor/tiktoken/     tiktoken encodings (offline; see its README)
webui/                 React 19 + TypeScript, built to dist/, served at /
scripts/               operational notebooks (Milvus / MinIO)
tests/
LightRAG/              trimmed LightRAG (MIT; see LightRAG/VENDOR.md)
```

`webui/`, `data/`, `logs/` and `.env` resolve from the package location, so the
app behaves the same from any working directory or after the folder is moved.

**Relocatable virtualenv** — uv's default `.venv` embeds absolute paths:

```bash
uv venv --relocatable --python 3.12
uv sync
```

## 9. Development

```bash
.venv/bin/python -m pytest tests -q       # full suite, ~30 s
.venv/bin/python -m pytest tests/test_x.py
```

- Tests use fakes; no Milvus, MinIO, Neo4j or gateway is needed.
- After changing a storage client, the model bridge or the gateway, verify once
  against the real service; the suite pins the contract, not the provider.
- `tests/conftest.py` checks the tiktoken encodings during collection and stops
  with restore instructions if they are missing — otherwise every chunking test
  blocks on a DNS lookup.
- New endpoints need a contract test in `tests/test_split_ingest_routes.py` and
  an entry in `tests/test_api_surface.py`.
- Frontend tests live beside the code (`webui/src/**/*.test.ts`).

Style: Python 3.12, type annotations, absolute `from rag_workbench...` imports,
`logging` rather than `print`; comments and commit messages in English.

## 10. Limits

- Token counts come from the API's usage field; marked estimated when absent.
- PDFs and images go through MinerU; without it MarkItDown is used (weaker PDF
  extraction).
- Queries are refused when the embedding model does not match the index;
  changing models means rebuilding.
- Conversion jobs run in an in-process thread pool; unfinished work is marked
  failed-and-retryable on restart.
- Request logs record path, status and duration — never keys, prompt text or
  document content.
- Documents ingested as `graph` or `archive` are not vector-searchable.
- Splitting and ingest are separate processes. The control plane starts them
  by default; with `AUTO_START_SERVICES` off and nothing started by hand, both
  endpoints answer 502 and each page says its service is not connected.
- Stopping the control plane stops the idle services it started; one with jobs
  in flight is left to finish (the next control plane finds it as external).
  Processes started elsewhere are left alone. The buttons do not reach another
  host, and cannot pause a service's internal queue.
- LightRAG's vectors and graph still go straight to Milvus / Neo4j: the gateway
  has no custom columns, delete-rows-by-filter, vectors on read-back or batch
  node/edge reads yet (see `docs/RAG-STORE-API-FEEDBACK.md`).

## 11. Further reading

- [`docs/FEATURES.md`](docs/FEATURES.md) — feature manual, per page (Chinese)
- [`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md) — outbound data interfaces (Chinese)
- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) — end-to-end data path, docx as the example
- [`docs/SPLIT-INGEST-SERVICES.md`](docs/SPLIT-INGEST-SERVICES.md) — the split/ingest and storage-framework design
- [`docs/RAG-STORE-API-FEEDBACK.md`](docs/RAG-STORE-API-FEEDBACK.md) — issues and requests filed against the gateway
- [`AGENTS.md`](AGENTS.md) — architecture rules and repository conventions
- [`LightRAG/VENDOR.md`](LightRAG/VENDOR.md) — what was trimmed from LightRAG
