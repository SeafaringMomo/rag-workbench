# rag-workbench — Model & RAG Workbench

A single-user FastAPI web prototype: OpenAI-compatible model health checks and chat, BGE embeddings, MinerU/MarkItDown document parsing and batch conversion, **LightRAG graph-augmented retrieval**, Milvus vector search, MinIO object storage, and a SQLite token usage ledger. Storage IO goes through the separate `rag-store` storage gateway; this repository keeps only the client side.

> Current testing-stage version: `v0.1.0`. Chinese documentation: [README.md](README.md).

## Features

| Page | Description |
| --- | --- |
| Overview | Pipeline entry points and recent jobs; staging footprint; model selection; service health; token usage |
| Split | **A page of its own.** Upload → parse → chunk, written to a local staging area with no index. Fast split (fixed tokens) or AI-assisted split (the model identifies semantic boundaries); optional QA-pair generation; optional MinerU parsing with a downloadable parse bundle; slice preview and ZIP download |
| Ingest | **A page of its own.** Three independent switches: MinIO (original + chunk set), Milvus (vectors), Neo4j (graph). Bucket, Milvus database and workspace are configurable; the Milvus collection name is decided by LightRAG and shown read-only |
| Knowledge Graph | Browse the entity/relation graph LightRAG extracted: entities ranked by degree, fuzzy search, click to expand a subgraph; a sigma/graphology force layout with zoom, drag, and entity/relation properties |
| Chat | Markdown rendering, multi-turn conversations, collapsible sources and entities; LightRAG retrieval modes are switchable |
| Conversion | MinerU batch conversion into a unified JSON (`schema: rag.document`) plus Markdown; ZIP download |
| Token Usage | Per-model call counts and tokens, plus recent calls |
| Settings | Five groups — chunking, AI chunking, QA pairs, MinerU, ingest defaults; each page's gear icon links to its group |
| Storage | Edit the MinIO / Milvus endpoints at runtime, probe the connections, reset to the `.env` values; shows both buckets and the collection |

## Topology: every external component is remote

**Only the workbench and the MCP gateway run on this machine.** Everything below is deployed on a remote host and reached through the address in `.env`; this repository contains no installer or compose file for any of them.

| Component | Purpose | Default port | Settings |
| --- | --- | --- | --- |
| Model gateway (OpenAI-compatible) | chat / embedding | provider-dependent | `AI_BASE_URL`, `AI_API_KEY`, `CHAT_MODEL`, `EMBEDDING_MODEL` |
| MinerU | document parsing | 30080 | `MINERU_URL` |
| Milvus | vector storage | 19530 (gRPC) | `MILVUS_URI` |
| MinIO | object storage | 9000 (S3 API) | `MINIO_ENDPOINT` |
| Neo4j | LightRAG graph storage (optional) | 7687 (bolt) | `NEO4J_URI` |

Address forms: `MILVUS_URI=http://10.63.59.6:19530`, `MINIO_ENDPOINT=10.63.59.6:9000`, `NEO4J_URI=bolt://10.63.59.6:7687`, `MINERU_URL=http://<host>:30080`. When one is unreachable its features fail without taking the others down, and the Overview page reports each one separately.

## Storage settings and auto-provisioning

The **Storage Settings** page lets you change the Milvus (gRPC, default `19530`) and MinIO (S3 API, default `9000`) host and port. Changes take effect immediately and are stored in the local SQLite database (`app_settings` table) — **`.env` is never rewritten**. "Restore .env defaults" clears the overrides. The page also provides direct links to:

- Milvus console: `http://<host>:9091`
- MinIO console: `http://<host>:9001`

Tolerance:

- The bucket named by `MINIO_BUCKET` is created when it does not exist.
- The Milvus database named by `MILVUS_DATABASE` is created when it does not exist. Milvus only allows letters, digits and underscores in database names; illegal characters are replaced with `_` and a warning is logged.
- A missing collection is created with the actual embedding dimension, an AUTOINDEX index, and is loaded.
- "Test connection" returns an error within seconds when a host is unreachable instead of hanging.

## Configuration

```bash
cp .env.example .env      # then fill in AI_API_KEY and the remote service endpoints
```

`.env.example` mirrors `.env` section for section — model services / Milvus·MinIO / MinerU / Neo4j / LightRAG / MCP gateway / local runtime — and every password or key in it is blank or a placeholder. `.env` holds secrets — **never commit it to any repository or send it to any external service**. Only `.env.example` belongs in git.

## Running

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync                      # creates .venv and installs from pyproject.toml
uv run python app.py         # or: uv run rag-workbench
```

Storage IO goes through the storage gateway by default, so **start the gateway first**
(it lives in the separate `rag-store` repository):

```bash
cd ../rag-store && docker run --rm -p 127.0.0.1:8765:8765 rag-store
# or from source: .venv/bin/python -m rag_store.gateway.main
```

The gateway serves REST (`/v1`) by default. This repository's client still uses
its MCP mounts, so start it with `RAG_STORE_MCP_ENABLED=true`.

To talk to Milvus / MinIO directly instead, set `RAG_STORE_STORAGE_MODE=direct` in
`.env`; the gateway is then not needed.

Open `http://127.0.0.1:8000` (host and port come from `HOST` / `PORT` in `.env`); the API docs are at `/docs`.

Nothing depends on the current working directory: `webui/`, `data/`, `logs/` and `.env` are resolved from the package location by `rag_workbench/paths.py`, so the app behaves the same when launched from anywhere or after the project directory is moved.

### Two steps: split first, ingest later

The knowledge base is two independent pages, and splitting never blocks on ingest:
**the split page writes only to the local staging area** (`data/staging/<doc_id>/`),
so it needs neither a database nor the storage gateway. The ingest page then decides
which stores receive the result.

| Step | Page | Endpoint | Output |
|---|---|---|---|
| Split | Split | `POST /api/split/jobs` (multipart) | `chunks.jsonl`, `chunks.md`, `text.txt`, `manifest.json` and the original under `data/staging/<doc_id>/` |
| Preview | Split | `GET /api/split/documents/{id}/chunks` | Paged slice text, page and heading |
| Download slices | Split | `GET /api/split/documents/{id}/chunks.zip` | ZIP: three slice formats + manifest + original + parse bundle |
| QA pairs | Split | `POST` / `GET /api/split/documents/{id}/qa`, `GET .../qa.zip` | `qa.jsonl` + `qa.csv` + `manifest.json` |
| Parse bundle | Split | `GET /api/split/documents/{id}/parse.zip` | MinerU Markdown (`content_list.json` / images are not written yet — see [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md)) |
| Ingest | Ingest | `POST /api/ingest/jobs` (JSON) | Writes to the selected MinIO / Milvus / Neo4j targets |
| Progress | Both | `GET /api/jobs`, `GET /api/jobs/{job_id}` | `jobs` / `job_items` / `job_steps` |

**Two split methods:**

- **Fast split** — LightRAG's fixed-token chunker; the length and overlap are
  **tokens**, not characters.
- **AI-assisted split** — the model sees one window of the original and returns
  "the first 12–20 characters of the next paragraph" as an anchor; the server
  locates it with `str.find` and cuts there. Model output therefore **never
  enters the index** — it only supplies positions. Anchors that cannot be found
  (hallucinated) are dropped and counted in `manifest.dropped_anchors`; when a
  whole window fails, `AI_CHUNK_FALLBACK_FIXED` decides between falling back to
  the fast splitter and failing the job.

**QA pairs:** at most X per slice, fewer is allowed. A failed model call skips
that slice only and never discards the chunk set.

**Ingest target combinations:** the three switches are independent and resolve to
four storage profiles:

| MinIO | Milvus | Neo4j | profile | Notes |
| :-: | :-: | :-: | --- | --- |
| ✓ | ✓ | ✓ | `full` | vectors + graph |
| ✓ | ✓ | | `vectors` | vectors only (`process_options=F!`, no entity extraction) |
| ✓ | | ✓ | `graph` | graph only (`NoopVectorDBStorage`), not vector-retrievable |
| ✓ | | | `archive` | archive original + slices, no index |
| | ✓ | ✓ | `full` | full index without the MinIO copy |
| | ✓ | | `vectors` | ditto |
| | | ✓ | `graph` | ditto |
| | | | — | rejected (422) |

Engines are pooled by `(profile, Milvus database, Neo4j database, workspace)` with
an LRU cap of `LIGHTRAG_ENGINE_POOL_SIZE`; each owns its event-loop thread and
connections. LightRAG reads `MILVUS_DB_NAME` / `NEO4J_DATABASE` /
`MILVUS_WORKSPACE` / `NEO4J_WORKSPACE` while constructing storages, so
construction is serialised: one global lock sets the variables, constructs, and
restores them.

**Ingesting an AI-split document** uses LightRAG's `C` strategy: the slices are
registered under a content hash of the text they belong to, and `chunking_func`
returns them for the duration of that call — so the index holds exactly the
slices that were downloaded, and a concurrent document cannot pick them up.

### Legacy endpoints (still available)

The old upload-and-ingest path remains: `POST /api/documents`,
`POST /api/documents/{id}/materialize`, `GET /api/documents/{id}/chunkset`. The new
pages do not call them.

### A relocatable virtual environment

A plain uv `.venv` embeds absolute paths and breaks when the project is copied. To ship the environment with the code, rebuild it in relocatable mode:

```bash
uv venv --relocatable --python 3.12
uv sync
```

The directory can then be tarred or rsynced elsewhere and still work. `bin/python` still points at the system interpreter, so the target host needs Python 3.12; rebuilding is safer across machines or architectures.

## Layout

```
app.py                 thin launcher, re-exports app; keeps `uvicorn app:app` working
rag_workbench/         the application package
  config.py            environment settings
  paths.py             project root / web / webui / data / logs anchors
  logging_config.py    logging
  core/                usage_store (SQLite ledger), model_registry, settings_store, object_store
  parsing/             document_parser (unified document schema), mineru_client
  services/            split (orchestration), ai_chunking (anchor-based semantic
                       splitting), qa (question/answer pairs), staging (local
                       chunk-set store), ingest (targets + engine pool),
                       chunking, documents, conversions, chat, engines,
                       lightrag_runtime (direct checkout import),
                       lightrag_bridge / lightrag_engine / lightrag_ingest
  clients/             outbound adapters: MCP gateway client + direct SDK fallback
  api/                 app.py + routes/ split by domain (split, ingest, settings are new)
webui/                 React 19 + TypeScript frontend (has a build step)
  src/api/             the single request boundary: client.ts, endpoints.ts, types.ts
  src/components/      shell and shared components; split/, ingest/ are page-specific
  src/pages/           overview, split, ingest, graph, chat, conversions, usage, settings, storage
  src/styles/          design tokens and global rules
  dist/                build output, mounted at / by FastAPI
scripts/               operational notebooks
tests/
LightRAG/              trimmed LightRAG source (MIT, vendored; imported from sys.path at runtime)
```

## Retrieval engines: native / LightRAG

A document is indexed by exactly one engine, and that choice decides **both the
chunker and all three storage locations**:

| engine | chunking | MinIO | Milvus | graph |
| --- | --- | --- | --- | --- |
| `native` (default) | workbench character chunker (`CHUNK_SIZE` / `CHUNK_OVERLAP`) | `MINIO_BUCKET` | `MILVUS_COLLECTION` | none |
| `lightrag` | LightRAG token chunker (`LIGHTRAG_CHUNK_TOKEN_SIZE` / `LIGHTRAG_CHUNK_OVERLAP_SIZE`) | `MINIO_BUCKET_LIGHTRAG` | `<workspace>_chunks_<model>_<dim>d` and two more | Neo4j node label `<workspace>` |

```bash
# choose the engine on upload
curl -X POST localhost:8000/api/documents \
  -F file=@a.pdf -F engine=lightrag -F chunk_size=900 -F chunk_overlap=120
# choose it when indexing a conversion
curl -X POST localhost:8000/api/conversions/<id>/index \
  -H 'content-type: application/json' -d '{"chunk_size":900,"chunk_overlap":120,"engine":"lightrag"}'
# query (LightRAG accepts multi-turn context and returns answer / sources / entities)
curl -X POST localhost:8000/api/chat -H 'content-type: application/json' \
  -d '{"message":"...","engine":"lightrag","lightrag_mode":"mix",
       "conversation_history":[{"role":"user","content":"previous question"},
                               {"role":"assistant","content":"previous answer"}]}'
# where each engine stores its data
curl localhost:8000/api/engines
# knowledge graph built by the LightRAG engine
curl -X POST 'localhost:8000/api/graph/labels/popular?limit=20'
curl -X POST 'localhost:8000/api/graph/subgraph?label=*&max_depth=2&max_nodes=200'
```

`chunk_size` / `chunk_overlap` are **characters** and apply only to the native
split; LightRAG chunks by token and has its own two keys, so neither value is
mistaken for the other. The upload page, conversion-index page and chat page all
expose the engine choice.

The documents table records `engine` and `bucket`: reindex reruns the original
engine, delete cleans up the original engine (Milvus chunks for native,
`adelete_by_doc_id` for LightRAG's chunks and graph contributions), and the
original is removed from its own bucket. The same file uploaded under the two
engines is not a duplicate — each gets its own index.

Both engines call the same `model_registry`, so model selection and token
accounting are shared. LightRAG names its collections
`<workspace>_<namespace>_<model>_<dim>d`, which never equals the workbench's own
collection.

LightRAG is no longer a pip dependency; it is **imported from a checkout beside the
project root**:

```bash
git clone https://github.com/HKUDS/LightRAG.git   # at the project root, directory name LightRAG
scripts/slim_lightrag.sh --dry-run                 # optional: preview what will be removed
scripts/slim_lightrag.sh                           # optional: drop the server UI, tests, examples
```

`rag_workbench/services/lightrag_runtime.py` resolves at runtime: an installed
`lightrag` package wins; otherwise `LightRAG/` is inserted into `sys.path` and
imported; with neither, it raises and names the expected path. So no
`lightrag-hku` dependency and no `lightrag-server` are needed. `LightRAG/` is a
trimmed copy (MIT) **checked into this repository**; see `LightRAG/VENDOR.md` for
what was removed and how to re-sync.

Settings (`.env`):

| Variable | Meaning |
| --- | --- |
| `DEFAULT_ENGINE` | Engine used when a request names none; `native` (default) or `lightrag` |
| `MINIO_BUCKET` | Native engine's originals bucket |
| `MINIO_BUCKET_LIGHTRAG` | LightRAG engine's originals bucket; empty means `<MINIO_BUCKET>-lightrag` |
| `LIGHTRAG_VECTOR_STORAGE` | Empty uses LightRAG's default (nano-vectordb under `data/lightrag`); set `MilvusVectorDBStorage` to reuse the existing Milvus |
| `LIGHTRAG_GRAPH_STORAGE` | Empty uses NetworkX (files under `data/lightrag`); set `Neo4JStorage` to write the knowledge graph into Neo4j |
| `LIGHTRAG_WORKSPACE` | Data isolation namespace, also the prefix of LightRAG's Milvus collections and Neo4j labels |
| `LIGHTRAG_CHUNK_TOKEN_SIZE` / `LIGHTRAG_CHUNK_OVERLAP_SIZE` | LightRAG's token chunker limits |
| `LIGHTRAG_AUTO_INDEX` | Legacy switch; only supplies the default engine when `DEFAULT_ENGINE` is unset |

LightRAG reads a second set of keys itself (`config.py` does not), and their names
differ from this project's: `NEO4J_USERNAME` (not `NEO4J_USER`), `MILVUS_DB_NAME`
(not `MILVUS_DATABASE`), `MAX_ASYNC_LLM` (LLM concurrency), and
`EMBEDDING_FUNC_MAX_ASYNC` (embedding concurrency); see `.env.example`.

The Neo4j driver is a runtime dependency in `pyproject.toml` (`neo4j>=5,<7`), so
`uv sync` installs it; graph ingest (the Neo4j checkbox) needs it.

**Ingest flow**: the original is written to the chosen engine's bucket, then the
file is parsed once to plain text. The native engine runs
"character chunk → embed → Milvus"; the LightRAG engine hands the text to
LightRAG's token chunker, which extracts entities and relations into its own
Milvus collections and Neo4j. The file is not parsed twice. A LightRAG failure
marks the document `error` (the original is kept, so it can be rebuilt) instead
of leaving a half-written index.

Note that LightRAG indexing costs far more than the native path: every chunk makes one or more LLM extraction calls, so it suits documents that benefit from graph retrieval rather than bulk loading.

## WebUI

The frontend is **React 19 + TypeScript + Vite**, sourced in `webui/` and built to
`webui/dist/`, which FastAPI mounts at `/`. It is the only UI: there is no
second, prebuilt frontend to fall back to.

```bash
cd webui
npm install          # first time
npm run dev          # http://127.0.0.1:5173, /api proxied to 8000
npm run build        # emits dist/; FastAPI picks it up on the next start
npm test             # vitest
```

Without a build, `/` answers 503 with the build command in the detail.
Unknown `/api/*` paths always stay 404 and are never answered with the HTML shell.

**Conventions**: `src/api/client.ts` is the single fetch boundary (errors and
downloads in one place), `endpoints.ts` has one function per endpoint so components
never build URLs, server data lives in react-query, and only theme and toasts are
global state (zustand). Model output renders through `react-markdown` +
`rehype-sanitize`, never `innerHTML`.

**The graph comes from the LightRAG engine**: only documents ingested into Neo4j
have entities and relations to show.

## MCP storage service (separate repository)

Milvus and MinIO are served by the **separate `rag-store` repository**, a storage gateway whose primary interface is REST (`/v1`) with MCP mounts for MCP-native clients. The workbench calls it over HTTP: it holds no MinIO credentials and never imports the gateway package.

Start order (the gateway must come first):

```bash
# 1. gateway, from the rag-store repository (MCP mounts must be enabled)
cd ../rag-store && RAG_STORE_MCP_ENABLED=true .venv/bin/python -m rag_store.gateway.main

# 2. the workbench
.venv/bin/python app.py
```

The gateway listens on `127.0.0.1:8765` by default, mounting `/mcp/vector` and `/mcp/object`, plus `/healthz`, `/metrics` and a `/v1` REST surface for stacks that do not speak MCP. **The MCP mounts are off by default** (`RAG_STORE_MCP_ENABLED=false`); while they are off `/mcp/*` answers 404, so the gateway must be started with `RAG_STORE_MCP_ENABLED=true` for the workbench. The workbench's port, token and inline-limit values must match the gateway's `.env`; a mismatch shows up as "MCP session could not be opened", indistinguishable from the gateway being down.

The workbench reads only the connection values from its own `.env` (`RAG_STORE_PUBLIC_URL` or `RAG_STORE_GATEWAY_HOST`/`RAG_STORE_GATEWAY_PORT`, `RAG_STORE_AUTH_MODE`, `RAG_STORE_DEV_TOKEN`, `RAG_STORE_MAX_INLINE_KB`), and **those must match the gateway's `.env`**. `RAG_STORE_STORAGE_MODE=gateway` (the default) routes storage through the gateway; `direct` falls back to the Milvus / MinIO SDKs.

The application side lives in `rag_workbench/clients/`: `gateway.py` owns sessions, auth and error classification; `vector_store.py` / `object_store.py` expose the same verbs the direct path did. Vectors travel as base64 float32, and objects above the inline limit switch to a presigned upload/download automatically.

Two boundaries are worth stating: the workbench talks to the gateway over **MCP only** (`/mcp/vector`, `/mcp/object`) and never calls `/v1`, while LightRAG's vectors and graph **bypass the gateway** entirely — it connects to `MILVUS_URI` / `NEO4J_URI` directly. Auth, validation, audit and metrics are documented in [`docs/GATEWAY-INTEGRATION.md`](docs/GATEWAY-INTEGRATION.md).

The tool list, `/v1` routes, auth flow and error semantics live in that repository's `README.md` and `INTERFACE.md`.

## Data-flow documents

- [`docs/PIPELINE-DOCX.md`](docs/PIPELINE-DOCX.md) (Chinese): one docx end to end — parsing, chunking, QA pairs, embedding, Milvus writes, and LightRAG's entity/relation extraction into Neo4j.
- [`docs/GATEWAY-INTEGRATION.md`](docs/GATEWAY-INTEGRATION.md) (Chinese): how the workbench talks to the gateway — auth and scopes, validation and isolation, data management, logging on both sides, and the known gaps.
- [`docs/STORAGE-MODES.md`](docs/STORAGE-MODES.md) (Chinese): the **planned** storage backend — rag-store only, `dev`/`oauth` auth, and how LightRAG would attach. **Not implemented**; the two boundaries above still describe the current code.
- [`docs/RAG-STORE-REQUIREMENTS.md`](docs/RAG-STORE-REQUIREMENTS.md) (Chinese): the interface changes the workbench needs from rag-store to carry LightRAG's storage contracts (G1–G3, V1–V3).
- [`docs/RAG-STORE-ISSUES.md`](docs/RAG-STORE-ISSUES.md) (Chinese): measured rag-store problems — OAuth bootstrap, edge semantics, MCP-vs-REST authorization gaps.

## Development notes

Imports use package-absolute paths (`from rag_workbench.config import settings`) — no relative imports, no `sys.path` tricks, no symlink shims. The workbench does not import `rag_store`; it reaches storage through the gateway's HTTP interface.

```bash
uv run python app.py            # or
uv run uvicorn app:app
```

Scripts and tests can import the packages the same way when run through `uv run`, which puts the installed packages on `sys.path`.

## Limitations

- Token counts come from the API's `usage` field; calls without usage are marked estimated/missing.
- PDFs and images go through MinerU and fall back to MarkItDown when it is unconfigured or unreachable (weaker PDF extraction).
- RAG refuses to query with an embedding model that does not match the stored vectors; switching models requires re-indexing.
- Conversions run on an in-process thread pool; unfinished jobs are marked failed/retryable after a restart.
- Request logs record only path, status code and latency — never keys, prompt bodies or document content.
