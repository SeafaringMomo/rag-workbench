/** DTOs mirroring the FastAPI models. Field names stay snake_case. */

export type Chunker = 'fixed' | 'ai'

export interface Chunk {
  index: number
  content: string
  tokens: number | null
  page: number | null
  section: string | null
  start?: number
  end?: number
}

export interface ChunkSet {
  manifest: Record<string, unknown> & {
    filename?: string
    chunker?: string
    chunk_unit?: string
    chunk_size?: number
    chunk_overlap?: number
    chunk_count?: number
    chars?: number
    parse_engine?: string
    llm_calls?: number
    dropped_anchors?: number
    fallback?: string | null
  }
  total: number
  offset: number
  limit: number
  chunks: Chunk[]
}

export interface QAPair {
  id: string
  doc_id: string
  filename: string
  chunk_index: number
  page: number | null
  section: string | null
  question: string
  answer: string
  model: string
  created_at: string
}

export interface QAPairs {
  total: number
  offset: number
  limit: number
  pairs: QAPair[]
}

export type JobKind = 'split' | 'ingest' | 'qa'
export type JobStatus = 'queued' | 'running' | 'completed' | 'partial' | 'failed'
export type StepStatus = 'processing' | 'completed' | 'skipped' | 'failed'

export interface JobItem {
  id: string
  job_id: string
  doc_id: string
  filename: string
  status: JobStatus
  message: string
  progress_done: number
  progress_total: number
  error: string | null
}

export interface JobStep {
  id: number
  job_id: string
  doc_id: string
  key: string
  status: StepStatus
  message: string
  updated_at: string
}

export interface Job {
  id: string
  kind: JobKind
  /** Model calls attributed to this job; zeros when it made none. */
  usage?: { calls: number; total_tokens: number }
  status: JobStatus
  params: Record<string, unknown>
  result: Record<string, unknown>
  message: string
  error: string | null
  created_at: string
  updated_at: string
  items: JobItem[]
  steps?: JobStep[]
}

export interface TargetAvailability {
  available: boolean
  error?: string
  bucket?: string
  /** Whether the bucket already exists; a first write creates it. */
  bucket_ready?: boolean
  databases?: string[]
  database?: string
  workspace?: string
  collection?: string
}

export interface IngestTargetsReport {
  minio: TargetAvailability
  milvus: TargetAvailability
  neo4j: TargetAvailability
  profiles: Record<string, { skip_kg: boolean; retrievable: boolean }>
}

export interface IngestTargetSettings {
  enabled: boolean
  bucket?: string | null
  database?: string | null
  workspace?: string | null
}

export interface IngestRequest {
  doc_ids: string[]
  targets: {
    minio: IngestTargetSettings
    milvus: IngestTargetSettings
    neo4j: IngestTargetSettings
  }
}

export interface IngestJobResponse {
  job_id: string
  status: JobStatus
  profile: string
  retrievable: boolean
  warnings: string[]
  documents: number
}


/** `/api/storage`: runtime overrides layered over the `.env` defaults. */
export interface StorageEndpoint {
  host: string
  port: number
}

export interface StorageSettings {
  milvus: StorageEndpoint & {
    uri: string
    database: string
    collection: string
    console_url: string
    console_port: number
  }
  minio: StorageEndpoint & {
    endpoint: string
    bucket: string
    lightrag_bucket: string
    console_url: string
    console_port: number
    secure: boolean
  }
  env: { milvus_uri: string; minio_endpoint: string }
  version?: string
}

export interface StorageProbeResult {
  milvus: {
    status: 'connected' | 'error'
    uri?: string
    database?: string
    collections?: string[]
    error?: string
  }
  minio: {
    status: 'connected' | 'error'
    endpoint?: string
    bucket?: string
    buckets?: string[]
    error?: string
  }
}

export interface ServiceHealth {
  name: string
  status: string
  error?: string
}

export interface ModelHealth {
  name: string
  category: string
  status: 'connected' | 'error'
  latency_ms: number
  error?: string
}

export interface HealthReport {
  models: ModelHealth[]
  services: ServiceHealth[]
}

export interface SettingsGroups {
  'chunking': Record<string, number>
  'ai-chunking': Record<string, number | string | boolean>
  'qa': Record<string, number | string>
  'mineru': Record<string, number | string | boolean>
  'ingest': Record<string, string>
}

export type SettingsGroup = keyof SettingsGroups

export interface EstimateResponse {
  chunk_estimate: number
  llm_calls: number
  chunking_calls: number
  qa_calls: number
}

export interface DocumentRow {
  id: string
  name: string
  status: string
  chunks: number
  chunk_size: number
  chunk_overlap: number
  chunker?: string
  parse_engine?: string
  qa_pairs?: number
  engine?: string
  ingest_profile?: string
  created_at: string
  error?: string | null
  bucket?: string
  collection_name?: string
}

export interface EngineInfo {
  name: string
  label: string
  chunk_unit: string
  chunk_size: number
  chunk_overlap: number
  chunker: string
  minio_bucket: string
  milvus_collection: string
  graph: string | null
}

/**
 * `GET /api/config` on the control plane.
 *
 * It carries only what the base shell and the shared pages render. The strategy
 * list, the MinerU flags and the conversion-worker count moved to `rag-split`'s
 * `/v1/config` (the split page calls that service directly), so they are no
 * longer part of this body. Task 13/15 rewires the pages that still read the old
 * keys; they are declared optional here so those reads keep compiling until then
 * rather than the type claiming a field the server no longer sends.
 */
export interface AppConfig {
  chat_model: string
  embedding_model: string
  models: { name: string; category: string; api_style: string }[]
  version: string
  /**
   * Where the two child apps are served: the base shell mounts each as a
   * micro-app iframe pointed at one of these public bases.
   */
  microapps?: { split: string; ingest: string }
  /** Retired with Task 8; served by `rag-split` until Task 13 rewires the page. */
  collection_name?: string
  default_engine?: string
  engines?: EngineInfo[]
  upload_max_mb?: number
  mineru_configured?: boolean
  mineru_extensions?: string[]
  mineru_async?: boolean
  conversion_workers?: number
}

/** One MinerU conversion row; `GET /api/conversions` returns these in `items`. */
export interface Conversion {
  id: string
  batch_id: string
  filename: string
  status: string
  stage?: string
  message?: string
  error?: string | null
  converter?: string
  page_count?: number
  block_count?: number
  char_count?: number
  image_count?: number
  document_id?: string | null
  created_at: string
  updated_at: string
}

/** The list route wraps the rows together with the parser's configuration. */
export interface ConversionList {
  mineru_configured: boolean
  mineru_async: boolean
  mineru_extensions: string[]
  items: Conversion[]
}

// -------------------------------------------------------------- usage ledger
/** The domains the ledger separates; each page reports its own. */
export type UsageDomain = 'split' | 'ingest' | 'chat' | 'other'

export interface UsageTotals {
  calls: number
  total_tokens: number
  input_tokens: number
  output_tokens: number
}

export interface UsageRow {
  created_at: string
  model: string
  task: string
  input_tokens: number
  output_tokens: number
  total_tokens: number
  latency_ms: number
  success: number
  estimated: number
  error?: string | null
  domain?: UsageDomain
  job_id?: string
}

export interface UsageSummary extends UsageTotals {
  successes: number
  models: { model: string; calls: number; total_tokens: number; successes: number }[]
  /** Totals per domain; a domain with no calls is absent, not zeroed. */
  domains: Partial<Record<UsageDomain, UsageTotals>>
  recent: UsageRow[]
}

/** The same summary narrowed to one domain; `totals` is that domain's row. */
export interface DomainUsageSummary extends UsageSummary {
  domain: UsageDomain
  totals: UsageTotals
}

/** One job's model cost, for the "this run" column on the split/ingest pages. */
export interface JobUsage extends UsageTotals {
  job_id: string
}

// --------------------------------------------------------- service processes

/**
 * One of the two services, as the control plane sees it.
 *
 * `external` is its own state rather than a flavour of running: the process
 * answers on the port but was not started here, so the page must not offer a
 * stop button for it.
 */
export interface ServiceRow {
  name: 'split' | 'ingest'
  label: string
  status: 'running' | 'external' | 'stopped'
  managed: boolean
  pid: number | null
  url: string
  busy: number
  error: string
}
