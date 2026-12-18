# rag-workbench — a document split and ingest workbench

A single-user RAG workbench that keeps parsing, splitting, indexing and
question answering as separate, individually repeatable steps — and can index
the same source text into either of two mutually exclusive retrieval engines:
the workbench's own **native** vector store, or a **LightRAG** graph index.

> Version `v0.2.0`. 中文文档: [README.md](README.md)

---

## 1. Why it is split this way

Getting a document from a file to "retrievable" has several steps that tend to
get in each other's way: chunking needs repeated tuning, a failed ingest should
not force a re-parse, and graph extraction is expensive enough that it should
not run on every attempt. So:

- **Split and ingest are two separate steps.** Splitting writes a local staging
  area and needs no database and no storage gateway; ingesting decides which
  stores to write. Tuning chunking triggers no reindex.
- **Two chunkers.** Fixed token windows, or AI-assisted splitting where the
  model returns only boundary *positions* — never text.
- **Three stores, three independent switches.** MinIO (objects), Milvus
  (vectors) and Neo4j (graph) are orthogonal; the expensive graph extraction
  can be skipped entirely.
- **Two engines, exclusive rather than layered.** One document is indexed by
  exactly one engine, which fixes both the chunking strategy and every storage
  location.
- **One storage selection point.** Business code sees ports, never backends;
  switching the storage path is one environment variable.

## 2. Features

| Page | What it does |
| --- | --- |
| Overview | Flow entry points, recent jobs, staging usage, model selection, service health, token summary |
| Split | Upload → parse → split; artifacts stay in `data/staging/<doc_id>/`. Chunk preview, ZIP download (three chunk formats + manifest + original + parse artifacts), optional Q&A pair generation, optional MinerU parsing |
| Ingest | Pick staged documents, toggle MinIO / Milvus / Neo4j independently, choose bucket / Milvus database / workspace; per-document progress and errors |
| Knowledge graph | Entities by degree, fuzzy search, click-to-expand subgraph; force-directed canvas (sigma + graphology) |
| Q&A | Markdown rendering, multi-turn history, collapsible sources and entities, selectable retrieval mode |
| Conversion | Batch MinerU conversion to a unified JSON schema + Markdown, downloadable as ZIP |
| Token usage | Calls and tokens per model, counted per domain (split / ingest / chat) |
| Settings | Five editable groups (chunking, AI chunking, Q&A, MinerU, ingest defaults), no restart needed |

**How the two chunkers differ**

- **Fixed** — LightRAG's token window chunker; sizes are **tokens**, not characters.
- **AI-assisted** — the model sees one window of the original and returns a
  12–20 character verbatim anchor for each new section; the server locates it
  with `str.find` and cuts there. **Model output never enters the index** — it
  only marks positions. An anchor that cannot be found is dropped and counted
  (`manifest.dropped_anchors`), never guessed.

**Ingest combinations**

| MinIO | Milvus | Neo4j | profile | Result |
| :-: | :-: | :-: | --- | --- |
| ✓ | ✓ | ✓ | `full` | original + vectors + graph |
| ✓ | ✓ | | `vectors` | original + vectors, no entity extraction (cheapest) |
| ✓ | | ✓ | `graph` | original + graph, not vector-searchable |
| ✓ | | | `archive` | archive only, no index |
| | ✓ | ✓ | `full` | same, without copying the original |
| | ✓ | | `vectors` | same |
| | | ✓ | `graph` | same |
| | | | — | rejected (422) |

Ticking Neo4j calls the LLM once per chunk to extract entities — an order of
magnitude more expensive than vectors alone. Good for documents where graph
retrieval pays off, not for bulk loading.

## 3. Architecture

```
                    ┌──────────────────────────────┐
  browser ─────────► │ FastAPI (api/routes/*)       │
                    └──────────────┬───────────────┘
                                   │ services/
              ┌────────────────────┼─────────────────────┐
              ▼                    ▼                     ▼
        split + staging      ingest + engine pool    chat / graph
        (local only)         (only engine builder)   (reads)
              │                    │
              │                    ▼
              │            ┌───────────────┐
              │            │  ports/       │  objects / vectors / graphs / kv
              │            └───────┬───────┘
              │                    ▼
              │            ┌───────────────┐
              │            │  runtime/     │  the only reader of STORAGE_BACKEND
              │            └───────┬───────┘
              │          ┌─────────┴─────────┐
              │          ▼                   ▼
              │   adapters/store/       adapters/direct/
              │   (rag-store HTTP)      (Milvus / MinIO / Neo4j SDKs)
              │
              ▼
        data/staging/<doc_id>/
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

**One LightRAG engine, two callers.** Its working directory holds the
document/entity KV shards and its storages are bound to the resolved Milvus
database and workspace, so writes and reads must reach the same instance.
`ingest.EnginePool` owns the pool and `lightrag_engine.get_engine()` delegates
to it; construction is serialised because LightRAG reads environment variables
while building storages.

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
uv run python app.py             # or: uv run rag-workbench
```

Open `http://127.0.0.1:8000` (see `HOST` / `PORT`), API docs at `/docs`.

**Storage** defaults to the rag-store gateway (`STORAGE_BACKEND=store`), so start
it first:

```bash
cd ../rag-store && .venv/bin/python -m rag_store.gateway.main
```

Set `STORAGE_BACKEND=direct` to skip the gateway and use the SDKs, or move a
single port back, e.g. `PORT_BACKENDS=graphs:direct`.

**With rag-store in oauth mode**, authorize once (device code, approved in a
browser — no callback server needed):

```bash
.venv/bin/python scripts/store_authorize.py
```

Tokens land in `RAG_STORE_TOKEN_FILE` (default `data/store-tokens.json`, mode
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
| LightRAG | `LIGHTRAG_VECTOR_STORAGE`, `LIGHTRAG_GRAPH_STORAGE`, `LIGHTRAG_WORKSPACE`, `DEFAULT_ENGINE` |
| Pipeline | `STAGING_DIR`, `MINERU_URL` |

Five groups are also editable at runtime through `/api/settings/<group>`:
effective immediately, without touching `.env`; deleting a group restores the
defaults.

## 7. Data egress

The workbench sends data to four kinds of external service: the model endpoint,
MinerU, the storage gateway (or directly connected databases), and — for entity
extraction — the same model endpoint again. What each one receives, which switch
controls it, and which traffic bypasses the workbench entirely are documented in
**[`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md)** (Chinese).

Highlights:

- Model endpoints receive **source fragments** (AI-split windows, Q&A slices,
  graph-extraction slices).
- MinerU receives **the whole original file**.
- The gateway receives split artifacts and vectors; **LightRAG's vectors and
  graph bypass the gateway** and connect to the databases directly.
- Objects above the inline ceiling are read through a presigned URL, so the
  bytes travel between this process and MinIO outside the gateway's audit; the
  workbench records its own `storage_ops` row.

## 8. Layout

```
app.py                 thin launcher so `uvicorn app:app` keeps working
rag_workbench/
  config.py            environment settings (relative paths resolve to the project root)
  paths.py             project root / webui / data / logs / tiktoken cache
  core/                model_registry, usage_store, settings_store, object_keys
  parsing/             document_parser (unified schema), mineru_client
  services/            split, ai_chunking, qa, staging, ingest, engines, chunking,
                       documents, conversions, chat,
                       lightrag_runtime / bridge / engine / ingest
  ports/               four storage interfaces, data classes, shared validation
  runtime/             the one place that picks a backend per port
  adapters/store/      rag-store `/v1` adapters
  adapters/direct/     SDK adapters + local JSON KV
  audit/               storage_ops, one shape for both backends
  api/                 app assembly + routes/ by domain
  vendor/tiktoken/     tiktoken encodings (offline; see its README)
webui/                 React 19 + TypeScript, built to dist/, served at /
scripts/               operational scripts (store_authorize.py)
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

## 11. Further reading

- [`docs/FEATURES.md`](docs/FEATURES.md) — feature manual, per page (Chinese)
- [`docs/DATA-EGRESS.md`](docs/DATA-EGRESS.md) — outbound data interfaces (Chinese)
- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) — end-to-end data path, docx as the example
- [`docs/SPLIT-INGEST-SERVICES.md`](docs/SPLIT-INGEST-SERVICES.md) — the split/ingest and storage-framework design
- [`docs/RAG-STORE-API-FEEDBACK.md`](docs/RAG-STORE-API-FEEDBACK.md) — issues and requests filed against the gateway
- [`AGENTS.md`](AGENTS.md) — architecture rules and repository conventions
- [`LightRAG/VENDOR.md`](LightRAG/VENDOR.md) — what was trimmed from LightRAG
