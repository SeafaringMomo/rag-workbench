/**
 * What the split app calls, and nothing else.
 *
 * The split app is served by `rag-split` itself (Task 14), so every path here
 * is that service's `/v1` surface — the control plane's `/api/split/*`,
 * `/api/settings/*` and `/api/conversions*` proxies are gone. `client.ts` in
 * `@rag-workbench/ui` prefixes `window.__API_BASE__` when the app is loaded in
 * the shell's iframe, so a relative `/v1/jobs` reaches this service and not the
 * parent's origin.
 */
import {
  del, download, get, getWithHeaders, post, postForm, put,
} from '@rag-workbench/ui'
import type {
  ChunkSet, Chunker, ConversionList, Job, QAPairs, UsageTotals,
} from '@rag-workbench/ui'

// ------------------------------------------------------------------- config
/** The split page's own body: models, upload limit and the MinerU flags. */
export interface SplitConfig {
  models: { name: string; category: string; api_style: string }[]
  upload_max_mb: number
  mineru_configured: boolean
  mineru_extensions: string[]
  split_chat_model: string
}

export const fetchConfig = () => get<SplitConfig>('/v1/config')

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
  /** Inline choices shown once the MinerU box is ticked; absent = settings panel. */
  mineruBackend?: string
  mineruParseMethod?: string
  mineruFallback?: boolean
  /** AI-mode fallback choice; absent = the settings panel. The model is `aiOptions.model`. */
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
  return postForm('/v1/jobs', data)
}

export const fetchChunks = (docId: string, offset = 0, limit = 100) =>
  get<ChunkSet>(`/v1/documents/${docId}/chunks?offset=${offset}&limit=${limit}`)

export const downloadChunks = (docId: string) =>
  download(`/v1/documents/${docId}/chunks.zip`, `${docId}-chunks.zip`)

export const downloadParse = (docId: string) =>
  download(`/v1/documents/${docId}/parse.zip`, `${docId}-parse.zip`)

export const regenerateQa = (docId: string, pairsPerChunk?: number, model?: string) =>
  post<{ job_id: string }>(`/v1/documents/${docId}/qa`,
    { pairs_per_chunk: pairsPerChunk ?? null, model: model ?? null })

export const fetchQaPairs = (docId: string, offset = 0, limit = 100) =>
  get<QAPairs>(`/v1/documents/${docId}/qa?offset=${offset}&limit=${limit}`)

export const downloadQa = (docId: string) =>
  download(`/v1/documents/${docId}/qa.zip`, `${docId}-qa.zip`)

// --------------------------------------------------------------------- jobs
/**
 * The split job list plus whether *this* service answered.
 *
 * The shell's `/api/jobs` merged three ledgers and named a silent one in
 * `X-Unavailable-Services`. Inside the split app the list comes from the split
 * service alone, so a failure is the query's own error: reachable means this
 * page's history is complete. The signature is kept so the page's polling and
 * the usage refresh do not split into two shapes.
 */
export async function fetchJobsWithAvailability(kind?: string, limit = 30): Promise<{
  jobs: Job[]
  unavailable: string[]
}> {
  try {
    const { body } = await getWithHeaders<{ jobs: Job[] }>(
      `/v1/jobs?${kind ? `kind=${kind}&` : ''}limit=${limit}`)
    return { jobs: body.jobs, unavailable: [] }
  } catch (error) {
    // A 4xx is an answer, not an outage; only a network/5xx failure leaves the
    // page unable to say what happened.
    const status = (error as { status?: number }).status ?? 0
    if (status >= 400 && status < 500) throw error
    return { jobs: [], unavailable: ['split'] }
  }
}

// -------------------------------------------------------------------- usage
/** This service's ledger, narrowed to the split domain for the page's card. */
export async function fetchSplitUsage(): Promise<UsageTotals> {
  const summary = await get<{ domains?: Record<string, UsageTotals> }>(
    '/v1/usage/summary')
  return summary.domains?.split
    ?? { calls: 0, total_tokens: 0, input_tokens: 0, output_tokens: 0 }
}

// ----------------------------------------------------------------- settings
export const fetchSettingGroup = (group: string) =>
  get<{ group: string; values: Record<string, unknown> }>(`/v1/settings/${group}`)
export const saveSettingGroup = (group: string, values: Record<string, unknown>) =>
  put<{ group: string; values: Record<string, unknown> }>(`/v1/settings/${group}`,
    { values })
export const resetSettingGroup = (group: string) =>
  del<{ group: string; values: Record<string, unknown> }>(`/v1/settings/${group}`)

// -------------------------------------------------------------- conversions
/** The list route wraps the rows; `items` is what the page renders. */
export const fetchConversions = (limit = 50) =>
  get<ConversionList>(`/v1/conversions?limit=${limit}`)
export const uploadConversions = (files: File[]) => {
  const data = new FormData()
  for (const file of files) data.append('files', file)
  return postForm<{
    batch_id: string
    items: { id: string; filename: string }[]
    rejected: { filename: string; error: string }[]
  }>('/v1/conversions', data)
}
export const retryConversion = (conversionId: string) =>
  post<{ id: string; status: string }>(`/v1/conversions/${conversionId}/retry`)
export const deleteConversion = (conversionId: string) =>
  del<{ success: boolean; id: string }>(`/v1/conversions/${conversionId}`)
export const downloadConversion = (conversionId: string, filename: string) =>
  download(`/v1/conversions/${conversionId}/download`, `${filename}.zip`)
