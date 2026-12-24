/**
 * One function per endpoint; components never build URLs themselves.
 *
 * This is the control plane's surface only. The splitter, the ingest page and
 * the conversions page are child apps now and call `rag-split` / `rag-ingest`
 * directly, so their endpoints live in `webui/split/src/api/endpoints.ts` and
 * `webui/ingest/src/api/endpoints.ts`. Task 12 continues this trim by retiring
 * the settings groups that belong to the services.
 */
import { del, get, getWithHeaders, post, put } from '@rag-workbench/ui'
import type {
  AppConfig, HealthReport, Job, ServiceRow, SettingsGroup, SettingsGroups,
  StorageProbeResult, StorageSettings, UsageSummary,
} from '@rag-workbench/ui'

// ------------------------------------------------------------------- config
export const fetchConfig = () => get<AppConfig>('/api/config')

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

// -------------------------------------------------------------------- jobs
/**
 * The merged job list plus the services that did not answer.
 *
 * `/api/jobs` fans out to both services and this process's own ledger; a
 * service that was down is named in `X-Unavailable-Services` and the list still
 * carries every job that did arrive.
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

// ------------------------------------------------------------------ usage
export const fetchUsage = () => get<UsageSummary>('/api/usage')

// ---------------------------------------------------------------- settings
export const fetchSettings = () => get<SettingsGroups>('/api/settings/groups')
export const fetchSettingGroup = (group: SettingsGroup) =>
  get<{ group: string; values: Record<string, unknown> }>(`/api/settings/${group}`)
export const saveSettingGroup = (group: SettingsGroup, values: Record<string, unknown>) =>
  put<{ group: string; values: Record<string, unknown> }>(`/api/settings/${group}`,
    { values })
export const resetSettingGroup = (group: SettingsGroup) =>
  del<{ group: string; values: Record<string, unknown> }>(`/api/settings/${group}`)

// ------------------------------------------------------------ service control
export const fetchServices = () => get<{ services: ServiceRow[] }>('/api/services')

export const startService = (name: ServiceRow['name']) =>
  post<ServiceRow>(`/api/services/${name}/start`)

/** `force` is a query flag, written so the endpoint scanner can still see the path. */
export const stopService = (name: ServiceRow['name'], force = false) =>
  post<ServiceRow>(`/api/services/${name}/stop` + (force ? '?force=true' : ''))
