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

- **Split and ingest are separate steps — and separate processes.** Splitting
  writes only to a local staging area (everything except conversions touches no
  database and no storage gateway); ingestion then selects the target stores.
  Tuning chunking triggers no reindex, and the split page still works with every
  store down.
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
- **Three frontends, each built and deployed on its own.** The control plane
  hosts the base shell; the split and ingest pages are served by their own
  services, so they remain complete pages with the control plane down.

## 2. Features

| Page | Function |
| --- | --- |
| Overview | Flow entry points, recent jobs, staging usage, model selection, service health, token summary |
| Split | Upload → parse → split; artifacts stay in `data/staging/<doc_id>/`. Chunk preview, ZIP download (three chunk formats + manifest + original + parse
artifacts). Chunk rows use LightRAG's field names (`id` / `chunk_order_index` /
`file_path` / `full_doc_id`); the parse bundle holds `markdown.md`,
`content_list.json`, `middle.json`, `model_output.json` and images (the last two
only when MinerU returns them). Optional Q&A pair generation (a run with no pairs
writes no `qa.jsonl` and ships a `README.txt` explaining why), optional MinerU
parsing. One of `rag-split`'s two tabs, beside Conversion |
| Ingest | Select staged documents, toggle MinIO / Milvus / Neo4j independently, choose bucket / Milvus database / workspace; per-document progress and errors. Served by `rag-ingest` |
| Knowledge graph | Entities by degree, fuzzy search, click-to-expand subgraph; force-directed canvas (sigma + graphology) |
| Q&A | Markdown rendering, multi-turn history, collapsible sources and entities, selectable retrieval mode |
| Conversion | Batch MinerU conversion to a unified JSON schema + Markdown, downloadable as ZIP; artifacts are local first, optionally mirrored to MinIO |
| Token usage | Calls and tokens per model, counted per domain (split / ingest / chat) |
| Settings | Split's five groups (chunking, AI chunking, Q&A, MinerU, split model) are edited on the split page; the ingest page presents only its model group (chat + embedding) — the ingest-defaults and engine groups stay on the backend but are not shown. `engine` does take effect (see §3); the per-job target inputs decide which stores are written only under `engine=lightrag`. The control plane keeps only the model picker and the storage endpoints |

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
  browser
   ├── :1579 ─►  ┌───────────────────────────────────────────┐
   │              │ rag-workbench (control plane, webui/base) │
   │              │ usage.sqlite3 / browser contract /        │
   │              │ service control / <micro-app> hosts       │
   │              └────────────┬──────────────────┬───────────┘
   │                           │ /api/chat        │ /api/graph/*
   │                           │ (HTTP forwards)  │ (HTTP forwards)
   │  :8101 ─►  ┌──────────────▼─────┐   ┌────────▼─────────────────┐
   └── :8102 ─►│ rag-split          │   │ rag-ingest               │
               │ webui/split        │   │ webui/ingest             │
               │ parse / split / QA │   │ strategies / LightRAG pool│
               │ / conversion       │   │ data/ingest.sqlite3      │
               │ data/split.sqlite3 │   │ data/lightrag/           │
               │ data/staging/<id>/ │   │                          │
               │ no storage except  │   │                          │
               │ conversions        │   │                          │
               └────────────────────┘   └───────────┬──────────────┘
                                                        ▼
                                        ┌──────────────────────────────┐
                                        │ rag_storage/ports/            │  objects / vectors / graphs / kv
                                        └───────────────┬──────────────┘
                                                        ▼
                                        ┌──────────────────────────────┐
                                        │ rag_storage/runtime/          │  the only reader of STORAGE_BACKEND
                                        └───────────────┬──────────────┘
                                   ┌────────────────────┴────────────────────┐
                                   ▼                                         ▼
                        rag_storage/adapters/store/              rag_storage/adapters/direct/
                        (rag-store HTTP)                         (Milvus / MinIO / Neo4j SDKs)
```

Each service hosts one frontend: the control plane mounts the base shell at `/`,
the split and ingest services mount their own app at `/` and the base loads them
through `<micro-app iframe>`. With the control plane down, `:8101` and `:8102`
are still complete pages.

**Five packages and their dependency arrows** (asserted by an AST scan in
`tests/control/test_layout.py`):

```
rag_workbench -> rag_core, rag_storage      (the control plane imports no plane)
rag_split     -> rag_core (+ rag_storage only in artifacts.py)
rag_ingest    -> rag_core, rag_storage
rag_storage   -> rag_core
rag_core      -> none
```

**Layering rules** (asserted by `tests/storage/test_storage_runtime.py`):

- Services see the four ports in `rag_storage/ports/` and never branch on which
  backend serves them.
- `rag_storage/runtime/` is the only module reading `STORAGE_BACKEND` /
  `PORT_BACKENDS`.
- Input validation lives in `rag_storage/ports/validate.py`, so bad arguments
  are refused before either backend sees them.
- Every write records a row through `rag_storage/audit/storage_ops.py`, keeping
  the direct path comparable with the gateway's own audit log.

**Engine → storage map** (defined once, in `rag_core/engines.py`):

| engine | Chunking | MinIO | Milvus | Graph |
| --- | --- | --- | --- | --- |
| `native` | workbench character chunker (see note) | `MINIO_BUCKET` | `MILVUS_COLLECTION` | none |
| `lightrag` | LightRAG token chunker | `MINIO_BUCKET_LIGHTRAG` | `<workspace>_chunks_<model>_<dim>d` etc. | Neo4j, label `<workspace>` |

Characters and tokens are not interchangeable, so the two parameter sets stay
separate.

> **Note:** the `native` row's "workbench character chunker" is the *designed*
> mapping. A document staged through the split service is always sliced by
> LightRAG's token chunker (`rag_split/split.py` passes `"lightrag"`), and
> `char-chunk` only embeds and writes those slices — it never re-chunks, so
> `CHUNK_SIZE` / `CHUNK_OVERLAP` do not take effect on that path.

> **Current state:** the ingest service's `engine` setting (the `ingest-model`
> group) selects the storage family — `rag_ingest.ingest.strategy_for()` returns
> `char-chunk` when the engine is `native` (writing `MILVUS_COLLECTION`) and
> `lightrag-graph` otherwise. The page has no control for it yet; set it through
> `/v1/settings/ingest-model` or `DEFAULT_ENGINE` in `.env`.
>
> **`native` ignores the three storage switches.** `char-chunk` writes only
> `MILVUS_COLLECTION`: it never writes Neo4j (ticked or not), and it writes
> vectors whether or not Milvus is ticked. The profile matrix above therefore
> holds only for `engine=lightrag`. Native retrieval needs at least one document
> ingested as `native`; with LightRAG-only ingests `MILVUS_COLLECTION` does not
> exist and the native branch keeps answering 「知识库中还没有可用的相关内容」.

**One LightRAG engine, and only in `rag-ingest`.** Its working directory holds
the document/entity KV shards and its storages are bound to the resolved Milvus
database and workspace, so writes and reads must reach the same instance — and
that instance lives only in the ingest service. The control plane's `/api/chat`,
`/api/graph/*` and `/api/lightrag/status` forward over `/v1`; they never build
an engine. `rag_ingest.strategies.engine_cache` owns the pool and construction is
serialised because LightRAG reads environment variables while building storages.

## 4. Stack

| Layer | Choice |
| --- | --- |
| Backend | Python 3.12, FastAPI, Pydantic v2, uvicorn; a uv workspace of five packages |
| Frontend | React 19, TypeScript, Vite; an npm workspace (base / split / ingest / shared) with [micro-app](https://micro-zoe.github.io/micro-app/) hosting the child apps; react-query, zustand; sigma + graphology; react-markdown + rehype-sanitize |
| Models | any OpenAI-compatible endpoint (`AI_BASE_URL`); chat and embedding both go through `rag_core/model_registry` |
| Parsing | MinerU (remote, optional); MarkItDown fallback |
| Storage | Milvus, MinIO, Neo4j (optional) |
| Retrieval | native, or [LightRAG](https://github.com/HKUDS/LightRAG) (trimmed copy vendored, MIT) |
| Gateway | [rag-store](https://github.com/) — separate repo, called over HTTP `/v1`, never imported |
| Local state | SQLite (usage ledger, job progress, settings overrides, storage audit), one file per process |
| Tests | pytest, vitest |

LightRAG and the tiktoken vocabularies ship **inside the repository**, so no
extra checkout or download is needed.

## 5. Quick start

Requires Python 3.12, [uv](https://docs.astral.sh/uv/), and Node 20+ for the
frontend build.

```bash
uv sync --all-packages --all-extras --inexact   # .venv with all five packages + dev
cp .env.example .env             # fill in AI_API_KEY and service addresses
```

`uv sync --all-packages --all-extras --inexact` is the required command: a bare
`uv sync` prunes the workspace members and the out-of-band `pytest` / `tiktoken`
/ `lightrag-hku`, and the next test run cannot start.

Splitting and ingest are each their own process and the control plane only owns
the browser contract and HTTP forwards. **The control plane starts both of them**
(`AUTO_START_SERVICES=true` by default), so one command is enough:

```bash
.venv/bin/python app.py                             # control plane
```

The services card on the Overview page shows each service and offers **start /
stop**. It only runs a process — nothing inside a service is changed. Stopping
one with jobs in flight asks first, because the stop cancels them.

You can still run them by hand in separate terminals (one code tree, one
`.venv`, one `.env`); the control plane detects a service started that way as
`external` and observes it without offering a stop button.

```bash
.venv/bin/python -m rag_split    # split, :8101
.venv/bin/python -m rag_ingest   # ingest, :8102
.venv/bin/python app.py          # control plane
```

Open the control plane's address (`HOST` / `PORT`; `.env.example` uses
`http://192.168.137.96:1579`), API docs at `/docs`. The split and ingest pages
can also be opened directly at `http://<host>:8101` / `:8102`, without the
control plane.

The three processes reach each other through `.env`: `SPLIT_SERVICE_URL` and
`INGEST_SERVICE_URL` are the control plane's addresses for the two services.
`SERVICE_TOKEN` is sent by the control plane as a request header; the services
**do not verify** it, and an empty value does not restrict callers to this host —
exposure is bounded by the bind address and firewall (which is why the `HOST` /
`SPLIT_HOST` note below matters). Each
service writes its own ledger, so no service calls back into the control plane.

`SPLIT_PUBLIC_URL` / `INGEST_PUBLIC_URL` are the addresses the micro-apps are
told to call (the injected `window.__API_BASE__`); `WEBUI_BASE_ORIGIN` is the
base shell's origin, which the two services allow through CORS. All three derive
from `HOST` when empty; set them only when a service or the control plane is
reached at another address.

`SPLIT_HOST` / `INGEST_HOST` are the addresses the two services **bind**, empty
meaning `127.0.0.1`; they do **not** follow `HOST`. The browser loads each
service's page directly (the base embeds it as a micro-app, and the child calls
its own service), so a remote browser must be able to reach 8101/8102: set these
to `0.0.0.0` and open the ports. They have no authentication, so do that only on
a trusted LAN. With just 1579 open, the remote pages say "service unreachable"
and the micro-apps stay blank — the processes are running, but bound to the LAN
address while the control plane still calls the loopback
`SPLIT_SERVICE_URL` / `INGEST_SERVICE_URL`.

**Storage** defaults to the rag-store gateway (`STORAGE_BACKEND=store`), so start
it first:

```bash
cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

Set `STORAGE_BACKEND=direct` to skip the gateway and use the SDKs, or move a
single port back, e.g. `PORT_BACKENDS=graphs:direct`.

**rag-store's CA certificate (required in `oauth` mode).** The gateway issues
its TLS certificate from a CA of its own, so this repository has to hold that
root certificate to verify it. The certificate differs per deployment and is
therefore **never committed**: it lives in `data/certs/`, and `data/` is ignored
as a whole (see the comment in `.gitignore`). `.env` refers to it by a path
relative to the project root:

```dotenv
RAG_STORE_CA_CERT=data/certs/rag-store-ca.crt
```

**To place or replace the certificate:**

1. Export the root certificate on the gateway host (it is written to the
   gateway's own `data/pki/ca.crt` by default):

   ```bash
   # on the gateway host
   rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt
   #   or copy the gateway's data/pki/ca.crt directly
   ```

2. Copy it into this repository as `data/certs/rag-store-ca.crt` (the name is
   yours to choose — point `RAG_STORE_CA_CERT` at whatever you use):

   ```bash
   mkdir -p data/certs
   cp /tmp/rag-store-ca.crt data/certs/rag-store-ca.crt
   ```

3. Make sure `.env`'s `RAG_STORE_CA_CERT` names that file. **Relative paths resolve
   against the project root**, not the directory the process was started in —
   the config layer does that for every filesystem setting.

4. Restart the control plane and `rag-ingest` (`rag_split` touches no storage,
   so it need not restart), then verify:

   ```bash
   .venv/bin/python -m pytest tests -q          # no certificate-related failures
   curl --cacert data/certs/rag-store-ca.crt https://<gateway>:8765/healthz
   ```

   The settings page's 「测试连接」 and the overview's health rows should be
   healthy again too.

> **The authorization command uses the same path resolution.** `rag-store-authorize`
> takes the gateway URL, CA and token path from `rag_core.config.settings`, so a
> relative `.env` value (`data/certs/...`) resolves against the project root and
> works from any directory. No need to pass absolute paths by hand.

**Symptoms and their causes:**

| Symptom | Cause |
| --- | --- |
| `FileNotFoundError: [Errno 2] No such file or directory` (the probe reports MinIO unavailable) | The path `RAG_STORE_CA_CERT` names does not exist. The store client loads the certificate while *constructing*, so it looks like a MinIO fault |
| `CERTIFICATE_VERIFY_FAILED` | The certificate is not this gateway's root (another gateway, or the gateway regenerated its CA). Export it again with the steps above |
| `SSLError: WRONG_VERSION_NUMBER` | That port is plain HTTP. That is a protocol setting such as `MINIO_SECURE`, not a CA problem |

Existing access/refresh tokens usually survive a certificate rotation; if the
gateway's OAuth data was reset too, re-run the authorization step below.

**Why three processes.** Splitting stays available with every store down
(everything outside conversions touches none), and the LightRAG engine has
exactly one owner (`rag-ingest`); the control plane holds no engine and imports
neither plane. All three must use the same LightRAG and tiktoken, or the
downloaded slices and the indexed slices disagree at their boundaries.

`/api/jobs` merges both services' ledgers with this process's own; when a
service is down the rest is still returned, with the missing one named in
`X-Unavailable-Services` and shown on the page as a non-blocking notice.
`/api/health` gives each service its own row, probed with a short timeout of
its own rather than the 30-minute ingest call timeout.

**LightRAG's vectors and graph still go straight to Milvus / Neo4j**
(`LIGHTRAG_VECTOR_STORAGE` / `LIGHTRAG_GRAPH_STORAGE`). The gateway capabilities
needed to move them behind rag-store's `/v1` — per-collection custom columns,
delete-rows-by-filter, vectors on read-back, batch node/edge reads — do not exist
yet; the live record is in the rag-store repository's
RAG-WORKBENCH-API-FEEDBACK.md.

**With rag-store in oauth mode**, authorize once (device code, approved in a
browser — no callback server needed). This repository owns that command:
`rag-store-authorize` lives in `rag_storage/adapters/store/authorize.py`, one
module away from the `token_store.py` that reads the file it writes.

```bash
.venv/bin/rag-store-authorize      # or: python -m rag_storage.adapters.store.authorize
```

It prints a `user_code` and a verification URL; approving it writes the token to
`RAG_STORE_TOKEN_FILE` (default `data/store-tokens.json`, mode 0600). `TokenStore`
refreshes it from then on, so this is not a recurring step. The gateway URL, CA
and client id come from `.env` and can be overridden per run:

```bash
.venv/bin/rag-store-authorize --scope rag:read --scope rag:write
```

Re-run it only when the gateway's OAuth data was reset, the client was
re-registered, or the token file was deleted — which shows up as a `401` from
store calls, or `invalid_grant: refresh token does not exist` in the log.

**Frontend** (npm workspace: the `shared` library plus three apps)

```bash
cd webui
npm install
npm run dev              # the base shell, 5173, /api proxied to 127.0.0.1:8000
npm run build            # builds base, then split, then ingest; each emits its own dist/
npm run build -w split   # one app (`-w ingest` likewise)
npm test                 # vitest over the whole workspace
```

Each app builds into `webui/<app>/dist/`, mounted at `/` by its service. Without
a build, `/` answers 503 with that app's build command; unknown `/api/*`
(control) and `/v1/*` (services) paths stay 404 rather than falling back to the
HTML shell.

**Offline deployment**: LightRAG and the tiktoken files are in-tree, so the
folder can be packaged and moved. Recreate `.venv` with
`uv venv --relocatable --python 3.12` first (see §8).

## 6. Configuration

`.env` (never committed) is the source of truth; `.env.example` is the template.

| Group | Keys |
| --- | --- |
| Server | `HOST`, `PORT`, `WEBUI_BASE_ORIGIN` |
| Models | `AI_BASE_URL`, `AI_API_KEY`, `CHAT_MODEL`, `EMBEDDING_MODEL`, `MODELS` |
| Chunking | `CHUNK_SIZE`, `CHUNK_OVERLAP`, `LIGHTRAG_CHUNK_TOKEN_SIZE`, `AI_CHUNK_*`, `QA_*` |
| Storage | `MILVUS_URI`, `MINIO_ENDPOINT`, `NEO4J_URI`, buckets and collections |
| Storage access | `STORAGE_BACKEND`, `PORT_BACKENDS`, `RAG_STORE_*` |
| Service split | `SPLIT_SERVICE_URL`, `INGEST_SERVICE_URL`, `SPLIT_PUBLIC_URL`, `INGEST_PUBLIC_URL`, `SPLIT_HOST`, `INGEST_HOST`, `AUTO_START_SERVICES`, `SERVICE_START_TIMEOUT`, `SERVICE_STOP_TIMEOUT`, `SERVICE_TOKEN`, `SERVICE_CALL_TIMEOUT`, `SPLIT_LEDGER`, `INGEST_LEDGER`, `SPLIT_MINIO_ENABLED` |
| LightRAG | `LIGHTRAG_VECTOR_STORAGE`, `LIGHTRAG_GRAPH_STORAGE`, `LIGHTRAG_WORKSPACE`, `DEFAULT_ENGINE` |
| Pipeline | `STAGING_DIR`, `MINERU_URL` |

Settings follow the page that owns them: the split page's five groups (chunking,
AI chunking, Q&A, MinerU, split model) are written to the split service's
`/v1/settings/<group>`, the ingest page's model group (`ingest-model`: chat and
embedding) to the ingest service's; the `ingest` defaults and `engine` stay in
the backend table but are not shown. A change takes effect immediately and does not
modify `.env`; deleting a group restores the defaults. The control plane's
settings page keeps only the model picker and the storage endpoints.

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
app.py                   thin launcher so `uvicorn app:app` keeps working
rag_core/                contracts and the storage-free shared layer (imports no sibling)
  config.py              environment settings (relative paths resolve to the project root)
  paths.py               project root / webui / data / logs / tiktoken cache
  ledger.py              the schema every process's ledger shares
  usage_store.py         SQLite ledger reads and writes (usage / jobs / settings / docs)
  usage_scope.py         the Token-domain ContextVar
  runtime_settings.py    knob resolution: app_settings > .env
  model_registry.py      model list, calls and accounting
  engines.py             engine -> storage names
  object_keys.py         object-key naming
  lightrag_runtime.py    loads the vendored LightRAG tree
  shared/                settings (RunSettings snapshot), chunks, staging
  parsing/               document_parser (unified schema), mineru_client, convert
  chunkers/              char, token, units, document (both splitters)
  proxy/client.py        the service clients (split / ingest)
  zip_headers.py         the download filename header
  webui.py               SPA hosting: window.__API_BASE__ injection, /assets, CORS
  vendor/tiktoken/       tiktoken encodings (offline; see its README)
rag_storage/             the storage port layer
  ports/                 four storage interfaces, data classes, shared validation
  adapters/store/        rag-store `/v1` adapters
  adapters/direct/       SDK adapters + local JSON KV
  runtime/               the single place that selects a backend per port
  audit/                 storage_ops, one shape for both backends
  object_store.py        byte writes that establish their bucket first
  settings_store.py      runtime overrides + probes for the Milvus / MinIO endpoints
rag_split/               the split and conversion service (:8101, two tabs)
  app.py __main__.py     FastAPI assembly + `python -m rag_split`
  routes.py              /v1 split, staging, QA, settings, config
  conversions_routes.py  /v1/conversions*
  conversions.py  artifacts.py   conversion execution and artifacts (local first, optional MinIO mirror)
  split.py  ai_chunking.py  qa.py  chunking.py   parse / split / QA
  jobs.py  settings.py  http.py  the job pool, the five groups, zip responses
rag_ingest/              the ingest service (:8102)
  app.py __main__.py     FastAPI assembly + `python -m rag_ingest`
  routes.py              /v1 documents, jobs, targets, query, graph, settings, usage
  ingest.py  jobs.py  chat.py  prefetch.py  embedding.py  settings.py
  strategies/            protocol + registry, char_chunk, lightrag_graph, engine_cache
  lightrag/              bridge, engine, ingest
rag_workbench/           the control plane (same name, smaller contents)
  api/app.py             assembly + base SPA
  api/routes/            jobs, system, usage, services, chat, graph
  api/services.py        registry of the two child processes (start / stop / status)
  api/runtime.py  api/model_guard.py
  proxy/jobs.py          /api/jobs fan-out and merge
webui/                   npm workspace: shared / base / split / ingest
  shared/                @rag-workbench/ui: client.ts (the only fetch boundary), ui, microapp
  base/                  the control plane's SPA (5173), served at / by rag_workbench
  split/                 the split micro-app (5181), served at / by rag_split
  ingest/                the ingest micro-app (5182), served at / by rag_ingest
tests/
LightRAG/                trimmed LightRAG (MIT; see LightRAG/VENDOR.md)
```

`webui/`, `data/`, `logs/` and `.env` resolve from the package location, so the
app behaves the same from any working directory or after the folder is moved.

**Relocatable virtualenv** — uv's default `.venv` embeds absolute paths:

```bash
uv venv --relocatable --python 3.12
uv sync --all-packages --all-extras --inexact
```

## 9. Development

```bash
.venv/bin/python -m pytest tests -q       # full suite, ~3 min
.venv/bin/python -m pytest tests/split -q # one group (control / split / ingest / storage)
.venv/bin/python -m pytest tests/test_x.py
```

- Tests use fakes; no Milvus, MinIO, Neo4j or gateway is needed.
- Tests are grouped by plane (`tests/README.md`): `rag_split` → `split/`,
  `rag_ingest` → `ingest/`, the control plane → `control/`; a change to
  `rag_core` or `rag_storage` runs `storage/` plus every group that uses it, and
  a change to `shared/` or `config.py` is the full suite.
- `tests/control/test_layout.py` is the package-boundary gate: an AST scan of
  imports that asserts the arrow diagram (the control plane imports no plane, the
  two planes never import each other, and `rag_split` names `rag_storage` in
  `artifacts.py` only).
- After changing a storage client, the model bridge or the gateway, verify once
  against the real service; the suite pins the contract, not the provider.
- `tests/conftest.py` checks the tiktoken encodings during collection and stops
  with restore instructions if they are missing — otherwise every chunking test
  blocks on a DNS lookup.
- New endpoints need a contract test and an entry in the right pinned surface
  list: `tests/control/test_api_surface.py` (control plane),
  `tests/split/test_split_surface.py`, `tests/ingest/test_ingest_surface.py`
  (the two services).
- Frontend tests live beside the code (`webui/**/*.test.ts(x)`), one vitest run
  over the whole workspace.

Style: Python 3.12, type annotations, absolute per-package imports (`from
rag_core...`, `from rag_workbench...`), `logging` rather than `print`; comments
and commit messages in English.

## 10. Limits

- Token counts come from the API's usage field; marked estimated when absent.
- PDFs and images go through MinerU; without it MarkItDown is used (weaker PDF
  extraction).
- Queries are refused when the embedding model does not match the index;
  changing models means rebuilding.
- Conversion jobs run in an in-process thread pool; unfinished work is marked
  failed-and-retryable on restart. Artifacts stay local in
  `data/conversions/<id>/`; `SPLIT_MINIO_ENABLED=true` mirrors them to MinIO.
- Request logs record path, status and duration — never keys, prompt text or
  document content.
- Under `lightrag`, documents ingested as `graph` or `archive` are not
  vector-searchable; a `graph` document's slices are still reachable through the
  graph. Under `engine=native` this is inverted: `char-chunk` writes only
  `MILVUS_COLLECTION`, so a `graph` document is vector-searchable and not
  reachable through the graph.
- Splitting and ingest are separate processes, each hosting its own frontend.
  The control plane starts them by default; with `AUTO_START_SERVICES` off and
  nothing started by hand, its split/ingest pages show "service not running"
  with a direct link, while `:8101` / `:8102` are reachable on their own.
- Stopping the control plane stops the idle services it started; one with jobs
  in flight is left to finish (the next control plane finds it as external).
  Processes started elsewhere are left alone. The buttons do not reach another
  host, and cannot pause a service's internal queue.
- LightRAG's vectors and graph still go straight to Milvus / Neo4j: the gateway
  has no custom columns, delete-rows-by-filter, vectors on read-back or batch
  node/edge reads yet (see the rag-store repository's RAG-WORKBENCH-API-FEEDBACK.md).

## 11. Further reading

- [`docs/FEATURES.md`](docs/FEATURES.md) — feature manual, per page (Chinese)
- [`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md) — outbound data interfaces (Chinese)
- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) — end-to-end data path, docx as the example
- [`docs/SPLIT-INGEST-SERVICES.md`](docs/SPLIT-INGEST-SERVICES.md) — the five-package layout, the three processes, the three frontends and the `/v1` surface
- [`AGENTS.md`](AGENTS.md) — architecture rules and repository conventions
- [`LightRAG/VENDOR.md`](LightRAG/VENDOR.md) — what was trimmed from LightRAG
