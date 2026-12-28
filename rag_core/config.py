"""Environment backed configuration for the single user RAG workbench."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

from rag_core.paths import DATA_DIR, ENV_FILE, LOGS_DIR, PROJECT_ROOT

# Explicit .env location: the project root, not the directory the process was
# started from, so the app behaves the same however it is launched or relocated.
load_dotenv(ENV_FILE)


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).lower() in {"1", "true", "yes", "on"}


def _public_url(port: int | str) -> str:
    """An address derived from HOST / `port`, for a browser to dial.

    A bind address of `0.0.0.0` or `::` is not an address to reach, so it falls
    back to the loopback; every other host is used as written. The base UI's
    own origin and the two services' public addresses all derive from here, so
    one wildcard HOST cannot leave three different ideas of the host behind.
    """
    host = os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1"
    if host in {"0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    return f"http://{host}:{port}"


def _control_url() -> str:
    """The control plane's own origin, derived from HOST / PORT.

    Used for the CORS allow-list default (`webui_base_origin_list`): the base
    page is loaded from the control plane, so that is the origin the two
    services see on a cross-origin call.
    """
    return _public_url(os.getenv("PORT", "1579"))


def _path(name: str, default: str) -> str:
    """Resolve a configured filesystem path against the project root.

    Relative values in `.env` (`data/usage.sqlite3`) mean "under the project",
    never "under whatever directory the process happened to start in", so a
    relocated checkout keeps using its own data instead of a stray ./data.
    """
    raw = os.getenv(name, default)
    path = Path(raw).expanduser()
    return str(path if path.is_absolute() else (PROJECT_ROOT / path).resolve())


@dataclass(frozen=True)
class ModelConfig:
    '''
    name: str,模型名称
    category: str，模型厂商
    api_style: str = "chat"，模型类别
    
    '''
    name: str
    category: str
    api_style: str = "chat"


@dataclass(frozen=True)
class Settings:
    # Credentials are `repr=False`: this object is a plain dataclass, and its
    # generated `__repr__` prints every field. Anything that logs or reports a
    # `Settings` -- a pytest assertion diff is enough -- would otherwise write
    # the model API key, the Milvus token, the MinIO secret and the gateway dev
    # token into the terminal and the test log. Reading a field is unchanged.
    base_url: str = os.getenv("AI_BASE_URL", "")
    api_key: str = field(default=os.getenv("AI_API_KEY", ""), repr=False)
    chat_model: str = os.getenv("CHAT_MODEL", "")
    embedding_model: str = os.getenv("EMBEDDING_MODEL", "")
    embedding_dimension: int = int(os.getenv("EMBEDDING_DIMENSION", "0"))
    milvus_uri: str = os.getenv("MILVUS_URI", "")
    milvus_token: str = field(default=os.getenv("MILVUS_TOKEN", ""), repr=False)
    milvus_database: str = os.getenv("MILVUS_DATABASE", "")
    collection: str = os.getenv("MILVUS_COLLECTION", "tmp_documents")
    minio_endpoint: str = os.getenv("MINIO_ENDPOINT", "")
    minio_access_key: str = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
    minio_secret_key: str = field(default=os.getenv("MINIO_SECRET_KEY", "minioadmin"), repr=False)
    minio_bucket: str = os.getenv("MINIO_BUCKET", "test-documents")
    # LightRAG keeps its originals and conversion artifacts in a bucket of its
    # own so a document indexed one way is not mixed into the other engine's
    # objects. Empty derives `<MINIO_BUCKET>-lightrag`.
    lightrag_minio_bucket: str = os.getenv("MINIO_BUCKET_LIGHTRAG", "")
    minio_secure: bool = _bool("MINIO_SECURE", False)
    # Web console ports of the two storage services (Milvus: 9091, MinIO: 9001).
    milvus_console_port: int = int(os.getenv("MILVUS_CONSOLE_PORT", "9091"))
    minio_console_port: int = int(os.getenv("MINIO_CONSOLE_PORT", "9001"))
    database_path: str = _path("USAGE_DATABASE", str(DATA_DIR / "usage.sqlite3"))
    log_path: str = _path("LOG_FILE", str(LOGS_DIR / "app.log"))
    log_max_bytes: int = int(os.getenv("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
    log_backup_count: int = int(os.getenv("LOG_BACKUP_COUNT", "5"))
    upload_dir: str = _path("UPLOAD_TEMP_DIR", str(DATA_DIR / "uploads"))
    max_upload_mb: int = int(os.getenv("MAX_UPLOAD_MB", "100"))
    chunk_size: int = int(os.getenv("CHUNK_SIZE", "900"))
    chunk_overlap: int = int(os.getenv("CHUNK_OVERLAP", "120"))
    # Which engine an ingest uses when the request does not name one.
    # `native` (the workbench chunker) or `lightrag` (graph index).
    # LIGHTRAG_AUTO_INDEX is the older switch for the same choice; it is read
    # only when DEFAULT_ENGINE is unset so one knob cannot silently override
    # the other.
    default_engine: str = os.getenv(
        "DEFAULT_ENGINE",
        "lightrag" if _bool("LIGHTRAG_AUTO_INDEX", False) else "native")
    health_cache_seconds: int = int(os.getenv("HEALTH_CACHE_SECONDS", "60"))
    # ------------------------------------------------------------- LightRAG
    # Empty leaves LightRAG on its own default (nano-vectordb, files under
    # data/lightrag). Set to MilvusVectorDBStorage to reuse the Milvus server;
    # LightRAG suffixes its collections by embedding model, so it never touches
    # the workbench's own chunk collection.
    lightrag_vector_storage: str = os.getenv("LIGHTRAG_VECTOR_STORAGE", "")
    lightrag_graph_storage: str = os.getenv("LIGHTRAG_GRAPH_STORAGE", "")
    # Prefixes LightRAG's Milvus collections (`<workspace>_<namespace>_...`)
    # and labels its Neo4j nodes, so the graph index is its own namespace.
    lightrag_workspace: str = os.getenv("LIGHTRAG_WORKSPACE", "")
    # LightRAG's chunker measures tokens, not characters, so it gets its own
    # knobs: sharing CHUNK_SIZE would silently interpret the native character
    # limit as a token count. Applied when the engine starts.
    lightrag_chunk_token_size: int = int(os.getenv("LIGHTRAG_CHUNK_TOKEN_SIZE", "1200"))
    lightrag_chunk_overlap_token_size: int = int(
        os.getenv("LIGHTRAG_CHUNK_OVERLAP_SIZE", "100"))
    # ------------------------------------------------------- storage gateway
    # Which backend serves each storage port is decided in
    # the control plane's `runtime` package from `STORAGE_BACKEND` /
    # `PORT_BACKENDS`; it is
    # deliberately not a field here, so nothing can read a second copy of it.
    # The gateway runs as its own service (its own repository), so the
    # workbench reads the handful of values it needs to *reach* it here rather
    # than importing the package. Variables are `RAG_STORE_*`, matching the
    # gateway's own `.env`.
    gateway_url: str = os.getenv("RAG_STORE_PUBLIC_URL", "")
    gateway_host: str = os.getenv("RAG_STORE_GATEWAY_HOST", "127.0.0.1")
    gateway_port: int = int(os.getenv("RAG_STORE_GATEWAY_PORT", "8765"))
    gateway_auth_mode: str = os.getenv("RAG_STORE_AUTH_MODE", "dev")
    gateway_dev_token: str = field(default=os.getenv("RAG_STORE_DEV_TOKEN", "dev-token"), repr=False)
    # The object endpoint's inline ceiling, mirrored for `put_bytes`'s choice
    # between an inline upload and a presigned one.
    gateway_max_inline_kb: int = int(os.getenv("RAG_STORE_MAX_INLINE_KB", "1024"))
    # The OAuth client pre-registered on the gateway (`rag-store-seed-client`),
    # and the CA its self-signed TLS uses. The CA is passed to `httpx.verify`
    # rather than exported as SSL_CERT_FILE, which would also change how the
    # workbench reaches the model provider.
    #
    # The CA path goes through `_path` like every other filesystem setting: it
    # lives under `data/certs/` (ignored, so a per-deployment certificate is
    # never committed), and `.env` writes it relative to the project root. A
    # bare `os.getenv` here resolved against the *process* directory instead, so
    # a service started from elsewhere failed to load the certificate at
    # construction and reported it as a storage outage.
    rag_store_client_id: str = os.getenv("RAG_STORE_CLIENT_ID", "workbench")
    rag_store_ca_cert: str = _path("RAG_STORE_CA_CERT", "")
    rag_store_token_file: str = _path("RAG_STORE_TOKEN_FILE",
                                      str(DATA_DIR / "store-tokens.json"))

    @property
    def gateway_base_url(self) -> str:
        """Where the gateway is reached: explicit URL, else host:port."""
        url = (self.gateway_url or "").strip().rstrip("/")
        return url or f"http://{self.gateway_host}:{self.gateway_port}"

    @property
    def webui_base_origin_list(self) -> list[str]:
        """The origins the base UI may be loaded from, for the CORS middleware.

        Unset derives the control plane's own origin, because that is where the
        browser loads the base and therefore the origin the two services see.
        """
        raw = (self.webui_base_origin or "").strip()
        if not raw:
            return [_control_url()]
        return [origin.strip().rstrip("/") for origin in raw.split(",")
                if origin.strip()]

    # ------------------------------------------------------------- MinerU
    mineru_url: str = os.getenv("MINERU_URL", "")
    mineru_backend: str = os.getenv("MINERU_BACKEND", "pipeline")
    mineru_parse_method: str = os.getenv("MINERU_PARSE_METHOD", "auto")
    mineru_lang: str = os.getenv("MINERU_LANG", "ch")
    mineru_formula_enable: bool = _bool("MINERU_FORMULA_ENABLE", True)
    mineru_table_enable: bool = _bool("MINERU_TABLE_ENABLE", True)
    mineru_timeout: int = int(os.getenv("MINERU_TIMEOUT", "900"))
    # MinerU 3.x hybrid backends take an effort level; pipeline ignores it.
    mineru_effort: str = os.getenv("MINERU_EFFORT", "medium")
    mineru_image_analysis: bool = _bool("MINERU_IMAGE_ANALYSIS", True)
    # Submit through /tasks and poll, so long parses do not hold one HTTP
    # connection open for the whole job and progress can be surfaced.
    mineru_async: bool = _bool("MINERU_ASYNC", True)
    mineru_poll_seconds: float = float(os.getenv("MINERU_POLL_SECONDS", "2"))
    # When MinerU is unreachable, fall back to the local MarkItDown converter.
    mineru_fallback: bool = _bool("MINERU_FALLBACK_TO_MARKITDOWN", True)
    # Extensions routed to MinerU; everything else uses a local converter.
    mineru_extensions: str = os.getenv(
        "MINERU_EXTENSIONS",
        ".pdf,.png,.jpg,.jpeg,.tif,.tiff,.bmp,.gif,.webp,.docx,.pptx,.xlsx")
    # How many conversions run at once. MinerU's own worker pool is small
    # (max_concurrent_requests), so more local parallelism only queues upstream.
    conversion_workers: int = int(os.getenv("CONVERSION_WORKERS", "2"))
    # ---------------------------------------------------------- split / staging
    # Chunk sets are written to a local staging area first. Splitting therefore
    # needs no database and no MCP gateway, and indexing later only reads it.
    staging_dir: str = _path("STAGING_DIR", str(DATA_DIR / "staging"))
    # Whether the split service's conversion artifacts are mirrored to MinIO.
    # Off by default: a conversion writes `data/conversions/<id>/...` on local
    # disk and the process never imports a storage client, so converting works
    # while the gateway, MinIO and Milvus are all down. `rag_split.artifacts`
    # reads the environment at call time and uses this only as the fallback.
    split_minio_enabled: bool = _bool("SPLIT_MINIO_ENABLED", False)
    # AI chunking: the model sees a window of text and returns boundary anchors
    # (never rewrite the body). `window_chars` is context size, not a slice
    # size; the limits below are enforced on the produced slices.
    ai_chunk_model: str = os.getenv("AI_CHUNK_MODEL", "")
    ai_chunk_window_chars: int = int(os.getenv("AI_CHUNK_WINDOW_CHARS", "3000"))
    ai_chunk_max_chars: int = int(os.getenv("AI_CHUNK_MAX_CHARS", "1500"))
    ai_chunk_min_chars: int = int(os.getenv("AI_CHUNK_MIN_CHARS", "200"))
    ai_chunk_workers: int = int(os.getenv("AI_CHUNK_WORKERS", "3"))
    ai_chunk_fallback_fixed: bool = _bool("AI_CHUNK_FALLBACK_FIXED", True)
    # ---------------------------------------------------------------- QA pairs
    qa_model: str = os.getenv("QA_MODEL", "")
    qa_pairs_per_chunk: int = int(os.getenv("QA_PAIRS_PER_CHUNK", "3"))
    qa_max_pairs_per_chunk: int = int(os.getenv("QA_MAX_PAIRS_PER_CHUNK", "10"))
    qa_workers: int = int(os.getenv("QA_WORKERS", "3"))
    # How many distinct LightRAG instances (storage profiles × databases ×
    # workspaces) may stay open; each owns a loop thread and its connections.
    lightrag_engine_pool_size: int = int(os.getenv("LIGHTRAG_ENGINE_POOL_SIZE", "6"))

    # ------------------------------------------------- service-to-service (P9)
    # The control plane calls the two services over loopback. `SERVICE_TOKEN`
    # is a guard rail, not authentication: an empty value is allowed for a
    # single-host deployment, and the services then refuse only non-loopback
    # callers.
    split_service_url: str = os.getenv("SPLIT_SERVICE_URL", "http://127.0.0.1:8101")
    ingest_service_url: str = os.getenv("INGEST_SERVICE_URL", "http://127.0.0.1:8102")
    # Each service's own browser-facing address: what its SPA is told to call
    # (`window.__API_BASE__`). Derived from HOST unless set, because a service
    # reached at a LAN address cannot be told to call 127.0.0.1.
    split_public_url: str = os.getenv("SPLIT_PUBLIC_URL") or _public_url(8101)
    ingest_public_url: str = os.getenv("INGEST_PUBLIC_URL") or _public_url(8102)
    # The origin the base UI is loaded from: the only cross-origin caller of the
    # two services. Comma-separated; empty derives the control plane's own
    # origin. `webui_base_origin_list` feeds the three apps' CORS middleware.
    webui_base_origin: str = os.getenv("WEBUI_BASE_ORIGIN", "")
    # The control plane can start the two services itself, so a single terminal
    # is enough. The waits below bound the health poll after a spawn and the
    # grace period after SIGTERM; neither is the 30-minute call timeout.
    auto_start_services: bool = _bool("AUTO_START_SERVICES", True)
    service_start_timeout: int = int(os.getenv("SERVICE_START_TIMEOUT", "90"))
    service_stop_timeout: int = int(os.getenv("SERVICE_STOP_TIMEOUT", "15"))
    service_token: str = os.getenv("SERVICE_TOKEN", "")
    # The legacy synchronous ingest blocks for as long as the write takes.
    service_call_timeout: int = int(os.getenv("SERVICE_CALL_TIMEOUT", "1800"))
    # Transition switches (removed in P15). `local` runs the plane inside this
    # process, which is how the suite and a single-process deployment work;
    # `remote` proxies to the service. Keeping both for one release lets the
    # three-process deployment be adopted without a flag day.
    # Each service owns a ledger; these name its file. The control plane keeps
    # `database_path` (usage + documents + its own jobs).
    split_ledger_path: str = _path("SPLIT_LEDGER", str(DATA_DIR / "split.sqlite3"))
    ingest_ledger_path: str = _path("INGEST_LEDGER", str(DATA_DIR / "ingest.sqlite3"))

    @property
    def models(self) -> list[ModelConfig]:
        raw = os.getenv("MODELS", "")
        if raw:
            models = []
            for item in raw.split(","):
                bits = item.strip().split(":")
                if len(bits) >= 2:
                    models.append(ModelConfig(bits[0], bits[1], bits[2] if len(bits) > 2 else "chat"))
            if models:
                # The default models are the ones requests fall back to, so they
                # must be selectable even when MODELS lists only alternatives;
                # a mismatch here surfaces as a 422 on every chat request.
                return _with_defaults(models, self.chat_model, self.embedding_model)
        #使用默认值    
        return [ModelConfig(self.chat_model, "deepseek", "chat"), ModelConfig(self.embedding_model, "bge", "embedding")]


def _with_defaults(models: list[ModelConfig], chat_model: str,
                   embedding_model: str) -> list[ModelConfig]:
    """Ensure the configured defaults appear in the model list.

    `MODELS` names what the picker offers; `CHAT_MODEL` / `EMBEDDING_MODEL` name
    what an unqualified request uses. If a default is missing from `MODELS`, the
    selectors reject the very model the app would otherwise use, so it is added
    back with its category inferred from the defaults it matches.
    """
    names = {model.name for model in models}
    result = list(models)
    if chat_model and chat_model not in names:
        result.insert(0, ModelConfig(chat_model, "deepseek", "chat"))
    if embedding_model and embedding_model not in names:
        result.append(ModelConfig(embedding_model, "bge", "embedding"))
    return result


settings = Settings()
