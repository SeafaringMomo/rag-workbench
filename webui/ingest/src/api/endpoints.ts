/**
 * What the ingest app calls, and nothing else.
 *
 * The ingest app is served by `rag-ingest` itself (Task 14), so every path here
 * is that service's `/v1` surface — the control plane's `/api/ingest/*` proxies
 * are gone. `client.ts` in `@rag-workbench/ui` prefixes `window.__API_BASE__`
 * when the app is loaded in the shell's iframe.
 */
import { del, get, getWithHeaders, post, put } from '@rag-workbench/ui'
import type {
  IngestJobResponse, IngestTargetsReport, IngestTargetSettings, Job, UsageTotals,
} from '@rag-workbench/ui'

// -------------------------------------------------------------------- ingest
export const fetchTargets = () => get<IngestTargetsReport>('/v1/targets')

/** The ingest page's pick list: staged chunk sets this service has not written. */
export const fetchStagedDocuments = () => get<{
  documents: {
    id: string
    name: string
    status?: string
    chunks: number
    chunker?: string
    parse_engine?: string
    qa_pairs?: number
    created_at: string
    staged: boolean
  }[]
  total: number
}>('/v1/documents')

export interface IngestJobRequest {
  doc_ids: string[]
  targets: {
    minio: IngestTargetSettings
    milvus: IngestTargetSettings
    neo4j: IngestTargetSettings
  }
}

/**
 * Submit one ingest job.
 *
 * The service takes a flat `TargetSpec` (booleans plus the names to write), not
 * the page's per-target `{enabled, ...}` blocks, so the page's state is
 * unwrapped here — components never build request bodies.
 */
export function createIngestJob(body: IngestJobRequest): Promise<IngestJobResponse> {
  const { minio, milvus, neo4j } = body.targets
  const targets = {
    minio: minio.enabled,
    milvus: milvus.enabled,
    neo4j: neo4j.enabled,
    bucket: minio.bucket ?? '',
    milvus_database: milvus.database ?? '',
    milvus_workspace: milvus.workspace ?? '',
    neo4j_database: neo4j.database ?? '',
    neo4j_workspace: neo4j.workspace ?? '',
  }
  return post<IngestJobResponse>('/v1/jobs', { doc_ids: body.doc_ids, targets })
}

export const deleteIndexedDocument = (docId: string) =>
  del<{ document_id: string; status: string }>(`/v1/documents/${docId}`)

// --------------------------------------------------------------------- jobs
/**
 * The ingest job list plus whether *this* service answered.
 *
 * The shell's `/api/jobs` merged three ledgers and named a silent one in
 * `X-Unavailable-Services`. Inside the ingest app the list comes from the
 * ingest service alone, so a failure is the query's own error: reachable means
 * this page's history is complete. The signature is kept so the page's polling
 * and the usage refresh do not split into two shapes.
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
    const status = (error as { status?: number }).status ?? 0
    if (status >= 400 && status < 500) throw error
    return { jobs: [], unavailable: ['ingest'] }
  }
}

// -------------------------------------------------------------------- usage
/** This service's ledger, narrowed to the ingest domain for the page's card. */
export async function fetchIngestUsage(): Promise<UsageTotals> {
  const summary = await get<{ domains?: Record<string, UsageTotals> }>(
    '/v1/usage/summary')
  return summary.domains?.ingest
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
