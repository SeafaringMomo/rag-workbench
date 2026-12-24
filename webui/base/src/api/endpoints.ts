/** One function per endpoint; components never build URLs themselves. */
import { del, download, get, getWithHeaders, post, postForm, put } from '@rag-workbench/ui'
import type {
  AppConfig, ChunkSet, Chunker, Conversion, ConversionList, DocumentRow,
  EstimateResponse, HealthReport, IngestJobResponse, IngestRequest,
  IngestTargetsReport, Job, JobUsage, QAPairs, ServiceRow, SettingsGroup,
  SettingsGroups,
  DomainUsageSummary, StorageProbeResult, StorageSettings, UsageDomain,
  UsageSummary,
} from '@rag-workbench/ui'

// ------------------------------------------------------------------- config
export const fetchConfig = () => get<AppConfig>('/api/config')
export const fetchDocuments = () => get<DocumentRow[]>('/api/documents')

// ------------------------------------------------- models, health, storage
export const saveModelSelection = (chatModel: string, embeddingModel: string) =>
  put<{ chat_model: string; embedding_model: string }>('/api/settings/models', {
    chat_model: chatModel,
    embedding_model: embeddingModel,
  })

export const fetchHealth = () => get<HealthReport>('/api/health')
export const checkHealth = () => post<HealthReport>('/api/health/check')

export const fetchStorage = () => get<StorageSettings>('/api/storage')
export const saveStorage = (body: {
  milvus_host: string
  milvus_port: number
  minio_host: string
  minio_port: number
}) => put<StorageSettings>('/api/storage', body)
export const probeStorage = () => post<StorageProbeResult>('/api/storage/probe')
export const resetStorage = () => post<StorageSettings>('/api/storage/reset')

// -------------------------------------------------------------------- split
export interface SplitForm {
  file: File
  chunker: Chunker
  chunkSize?: number | null
  chunkOverlap?: number | null
  aiOptions?: {
    model?: string
    window_chars?: number | null
    max_chars?: number | null
    min_chars?: number | null
  }
  useMineru: boolean
  /** Inline choices shown once the MinerU box is ticked; absent = settings page. */
  mineruBackend?: string
  mineruParseMethod?: string
  mineruFallback?: boolean
  /** AI-mode fallback choice; absent = the settings page. The model is `aiOptions.model`. */
  aiFallbackFixed?: boolean
  qaPairs: number
  qaModel?: string
}

export function createSplitJob(form: SplitForm): Promise<{
  job_id: string
  document_id: string
  filename: string
  status: string
  chunker: string
}> {
  const data = new FormData()
  data.append('file', form.file)
  data.append('chunker', form.chunker)
  if (form.chunkSize != null) data.append('chunk_size', String(form.chunkSize))
  if (form.chunkOverlap != null) data.append('chunk_overlap', String(form.chunkOverlap))
  if (form.aiOptions?.model) data.append('ai_model', form.aiOptions.model)
  if (form.aiOptions?.window_chars != null) {
    data.append('ai_window_chars', String(form.aiOptions.window_chars))
  }
  if (form.aiOptions?.max_chars != null) {
    data.append('ai_max_chars', String(form.aiOptions.max_chars))
  }
  if (form.aiOptions?.min_chars != null) {
    data.append('ai_min_chars', String(form.aiOptions.min_chars))
  }
  data.append('use_mineru', form.useMineru ? 'true' : 'false')
  if (form.mineruBackend) data.append('mineru_backend', form.mineruBackend)
  if (form.mineruParseMethod) data.append('mineru_parse_method', form.mineruParseMethod)
  if (form.mineruFallback !== undefined) {
    data.append('mineru_fallback', form.mineruFallback ? 'true' : 'false')
  }
  if (form.aiFallbackFixed !== undefined) {
    data.append('ai_fallback_fixed', form.aiFallbackFixed ? 'true' : 'false')
  }
  data.append('qa_pairs', String(form.qaPairs))
  if (form.qaModel) data.append('qa_model', form.qaModel)
  return postForm('/api/split/jobs', data)
}

export const fetchChunks = (docId: string, offset = 0, limit = 100) =>
  get<ChunkSet>(`/api/split/documents/${docId}/chunks?offset=${offset}&limit=${limit}`)

export const downloadChunks = (docId: string) =>
  download(`/api/split/documents/${docId}/chunks.zip`, `${docId}-chunks.zip`)

export const downloadParse = (docId: string) =>
  download(`/api/split/documents/${docId}/parse.zip`, `${docId}-parse.zip`)

export const deleteStagedDocument = (docId: string) =>
  del<{ success: boolean }>(`/api/split/documents/${docId}`)

export const regenerateQa = (docId: string, pairsPerChunk?: number, model?: string) =>
  post<{ job_id: string }>(`/api/split/documents/${docId}/qa`,
    { pairs_per_chunk: pairsPerChunk ?? null, model: model ?? null })

export const fetchQaPairs = (docId: string, offset = 0, limit = 100) =>
  get<QAPairs>(`/api/split/documents/${docId}/qa?offset=${offset}&limit=${limit}`)

export const downloadQa = (docId: string) =>
  download(`/api/split/documents/${docId}/qa.zip`, `${docId}-qa.zip`)

export const estimateSplit = (body: {
  text: string
  chunker: Chunker
  chunk_size?: number | null
  chunk_overlap?: number | null
  ai_options?: Record<string, unknown>
  qa_pairs?: number
}) => post<EstimateResponse>('/api/split/estimate', body)

// -------------------------------------------------------------------- jobs
export const fetchJobs = (kind?: string, limit = 30) =>
  get<Job[]>(`/api/jobs?${kind ? `kind=${kind}&` : ''}limit=${limit}`)

/**
 * The job list plus the services that did not answer.
 *
 * The body stays a plain list so the overview page can render it directly;
 * a service that was down is named in `X-Unavailable-Services`. Reading it
 * here keeps the header name out of the components.
 */
export async function fetchJobsWithAvailability(kind?: string, limit = 30): Promise<{
  jobs: Job[]
  unavailable: string[]
}> {
  const { body, headers } = await getWithHeaders<Job[]>(
    `/api/jobs?${kind ? `kind=${kind}&` : ''}limit=${limit}`)
  const header = headers.get('X-Unavailable-Services') ?? ''
  const unavailable = header.split(',').map(name => name.trim()).filter(Boolean)
  return { jobs: body, unavailable }
}

export const fetchJob = (jobId: string) => get<Job>(`/api/jobs/${jobId}`)

// ------------------------------------------------------------------ ingest
export const fetchTargets = () => get<IngestTargetsReport>('/api/ingest/targets')
export const fetchStagedDocuments = () => get<{
  documents: {
    id: string
    name: string
    status: string
    chunks: number
    chunker?: string
    parse_engine?: string
    qa_pairs?: number
    created_at: string
    staged: boolean
  }[]
  total: number
}>('/api/ingest/documents')
export const createIngestJob = (body: IngestRequest) =>
  post<IngestJobResponse>('/api/ingest/jobs', body)
export const deleteIndexedDocument = (docId: string) =>
  del<{ success: boolean }>(`/api/ingest/documents/${docId}`)

// ------------------------------------------------------------------ usage
export const fetchUsage = () => get<UsageSummary>('/api/usage')
export const fetchDomainUsage = (domain: UsageDomain) =>
  get<DomainUsageSummary>(`/api/usage?domain=${domain}`)
/** One job's model cost; a job that made no model calls answers zeros. */
export const fetchJobUsage = (jobId: string) =>
  get<JobUsage>(`/api/usage/jobs/${jobId}`)

// ---------------------------------------------------------------- settings
export const fetchSettings = () => get<SettingsGroups>('/api/settings/groups')
export const fetchSettingGroup = (group: SettingsGroup) =>
  get<{ group: string; values: Record<string, unknown> }>(`/api/settings/${group}`)
export const saveSettingGroup = (group: SettingsGroup, values: Record<string, unknown>) =>
  put<{ group: string; values: Record<string, unknown> }>(`/api/settings/${group}`,
    { values })
export const resetSettingGroup = (group: SettingsGroup) =>
  del<{ group: string; values: Record<string, unknown> }>(`/api/settings/${group}`)

// ------------------------------------------------------------- conversions
/** The list route wraps the rows; `items` is what the page renders. */
export const fetchConversions = (limit = 50) =>
  get<ConversionList>(`/api/conversions?limit=${limit}`)
export const fetchConversion = (conversionId: string) =>
  get<Conversion>(`/api/conversions/${conversionId}`)
export const uploadConversions = (files: File[]) => {
  const data = new FormData()
  for (const file of files) data.append('files', file)
  return postForm<{
    batch_id: string
    items: { id: string; filename: string }[]
    rejected: { filename: string; error: string }[]
  }>('/api/conversions', data)
}
export const retryConversion = (conversionId: string) =>
  post<{ id: string; status: string }>(`/api/conversions/${conversionId}/retry`)
export const deleteConversion = (conversionId: string) =>
  del<{ success: boolean; id: string }>(`/api/conversions/${conversionId}`)

// ------------------------------------------------------------ service control
export const fetchServices = () => get<{ services: ServiceRow[] }>('/api/services')

export const startService = (name: ServiceRow['name']) =>
  post<ServiceRow>(`/api/services/${name}/start`)

/** `force` is a query flag, written so the endpoint scanner can still see the path. */
export const stopService = (name: ServiceRow['name'], force = false) =>
  post<ServiceRow>(`/api/services/${name}/stop` + (force ? '?force=true' : ''))
