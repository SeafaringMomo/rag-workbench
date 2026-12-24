import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, Database, Loader2, RefreshCw, Settings2 } from 'lucide-react'
import {
  createIngestJob, deleteIndexedDocument, fetchIngestUsage,
  fetchJobsWithAvailability, fetchStagedDocuments, fetchTargets,
} from './api/endpoints'
import type { IngestTargetSettings } from '@rag-workbench/ui'
import {
  Badge, Card, DomainUsageCard, Empty, formatTime, ServiceNotice, useAppStore,
  useRefreshUsageOnCompletion,
} from '@rag-workbench/ui'
import IngestJobList from './components/IngestJobList'
import { SettingsPanel } from './SettingsPanel'

/**
 * The ingest page: three independent switches.
 *
 * The profile the combination resolves to is shown live, because switching off
 * Milvus changes what retrieval can do, and switching off everything is not a
 * valid request. Names are pre-filled from the server's resolved defaults; the
 * Milvus collection is read-only because LightRAG fixes it.
 *
 * This page is the `ingest` micro-app; it talks to `rag-ingest`'s `/v1`
 * directly, and its settings open in a drawer instead of the base shell's
 * settings route, which does not exist inside this app.
 */
export default function IngestPage() {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const targets = useQuery({ queryKey: ['targets'], queryFn: fetchTargets })
  const jobs = useQuery({
    queryKey: ['jobs', 'ingest'],
    queryFn: () => fetchJobsWithAvailability('ingest', 20),
    refetchInterval: 2500,
  })
  // A finish is what changes the numbers, so refresh the card on that edge.
  useRefreshUsageOnCompletion(jobs.data?.jobs)
  const ingestUnavailable = (jobs.data?.unavailable ?? []).includes('ingest')

  const [minio, setMinio] = useState<IngestTargetSettings>({ enabled: false })
  const [milvus, setMilvus] = useState<IngestTargetSettings>({ enabled: true })
  const [neo4j, setNeo4j] = useState<IngestTargetSettings>({ enabled: true })
  // Staged documents are the split page's output: the pick list comes from the
  // `documents` rows, not the split job history, so a trimmed job list does not
  // hide a document that is still on disk.
  const staged = useQuery({
    queryKey: ['staged-documents'],
    queryFn: fetchStagedDocuments,
  })
  const [selected, setSelected] = useState<string[]>([])
  // `null` keeps the settings drawer closed; a group id opens it there.
  const [settingsGroup, setSettingsGroup] = useState<string | null>(null)
  const stagedDocuments = staged.data?.documents ?? []

  const profile = useMemo(() => {
    if (minio.enabled && milvus.enabled && neo4j.enabled) return 'full'
    if (milvus.enabled && neo4j.enabled) return 'full'
    if (milvus.enabled) return 'vectors'
    if (neo4j.enabled) return 'graph'
    if (minio.enabled) return 'archive'
    return ''
  }, [minio.enabled, milvus.enabled, neo4j.enabled])

  const submit = useMutation({
    mutationFn: () => createIngestJob({
      doc_ids: selected,
      targets: { minio, milvus, neo4j },
    }),
    onSuccess: result => {
      toast(`已加入入库队列（${result.profile}）`, 'ok')
      setSelected([])
      queryClient.invalidateQueries({ queryKey: ['jobs', 'ingest'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  const available = targets.data
  const busy = submit.isPending

  return (
    <>
      <header className="page-head">
        <div>
          <h1>文档入库</h1>
          <p>选择要写入的存储。三项互相独立；至少选择一项。</p>
        </div>
        <button className="btn" onClick={() => targets.refetch()}>
          <RefreshCw size={14} /> 刷新目标状态
        </button>
      </header>

      <div className="grid grid--3">
        <Card title="对象存储（MinIO）" hint="保存原件与切片包，作为存档。">
          <TargetSwitch
            title="写入 MinIO"
            enabled={minio.enabled}
            disabled={available ? !available.minio.available : false}
            onToggle={enabled => setMinio({ ...minio, enabled })}
            unavailable={available?.minio.error}
          />
          <div className="divider" />
          <label className="field">
            <span className="field__label">Bucket</span>
            <input className="input" value={minio.bucket ?? available?.minio.bucket ?? ''}
                   onChange={event => setMinio({ ...minio, bucket: event.target.value })}
                   placeholder={available?.minio.bucket ?? '默认 bucket'} />
          </label>
          <p className="field__hint">
            {available?.minio.available
              ? (available.minio.bucket_ready === false
                  ? `首次写入时自动创建：${available.minio.bucket ?? '—'}`
                  : `当前可用：${available.minio.bucket ?? '—'}`)
              : '网关不可用，可稍后重试或改用 direct 模式。'}
          </p>
        </Card>

        <Card title="向量库（Milvus）" hint="切片与向量，供检索使用。">
          <TargetSwitch
            title="写入 Milvus"
            enabled={milvus.enabled}
            onToggle={enabled => setMilvus({ ...milvus, enabled })}
          />
          <div className="divider" />
          <label className="field">
            <span className="field__label">数据库</span>
            <input className="input" list="milvus-databases"
                   value={milvus.database ?? available?.milvus.database ?? ''}
                   onChange={event => setMilvus({ ...milvus, database: event.target.value })}
                   placeholder={available?.milvus.database ?? 'default'} />
            <datalist id="milvus-databases">
              {(available?.milvus.databases ?? []).map(name => (
                <option key={name} value={name} />
              ))}
            </datalist>
          </label>
          <label className="field" style={{ marginTop: 10 }}>
            <span className="field__label">Workspace（集合前缀）</span>
            <input className="input" value={milvus.workspace ?? available?.milvus.workspace ?? ''}
                   onChange={event => setMilvus({ ...milvus, workspace: event.target.value })} />
          </label>
          <label className="field" style={{ marginTop: 10 }}>
            <span className="field__label">集合名（由 LightRAG 决定，只读）</span>
            <input className="input" readOnly
                   value={available?.milvus.collection ?? '—'} />
          </label>
        </Card>

        <Card title="图数据库（Neo4j）" hint="实体与关系，供图谱浏览。">
          <TargetSwitch
            title="写入 Neo4j"
            enabled={neo4j.enabled}
            onToggle={enabled => setNeo4j({ ...neo4j, enabled })}
          />
          <div className="divider" />
          <label className="field">
            <span className="field__label">数据库</span>
            <input className="input" value={neo4j.database ?? available?.neo4j.database ?? ''}
                   onChange={event => setNeo4j({ ...neo4j, database: event.target.value })}
                   placeholder={available?.neo4j.database ?? 'neo4j'} />
          </label>
          <label className="field" style={{ marginTop: 10 }}>
            <span className="field__label">Workspace</span>
            <input className="input" value={neo4j.workspace ?? available?.neo4j.workspace ?? ''}
                   onChange={event => setNeo4j({ ...neo4j, workspace: event.target.value })} />
          </label>
          <p className="field__hint">修改数据库会重启对应引擎，正在运行的任务会等待其结束。</p>
        </Card>
      </div>

      <Card
        title="待入库文档"
        hint="这些文档已完成切分，尚未建立索引。"
        actions={
          <>
            <button className="btn" onClick={() => setSelected(
              selected.length === (stagedDocuments.length)
                ? []
                : stagedDocuments.map(row => row.id))}>
              {selected.length === (stagedDocuments.length) && selected.length > 0
                ? '取消全选' : '全选'}
            </button>
            <button className="btn btn--primary"
                    disabled={!profile || selected.length === 0 || busy}
                    onClick={() => submit.mutate()}>
              {busy
                ? <><Loader2 size={15} className="spin" /> 提交中…</>
                : <><Database size={15} /> 入库（{selected.length}）</>}
            </button>
          </>
        }
      >
        {staged.isLoading ? <Empty>加载中…</Empty>
          : staged.isError ? <Empty>{(staged.error as Error).message}</Empty>
            : (stagedDocuments.length) === 0 ? (
              <Empty>
                暂无可入库文档。请先在「文档切分」页完成切分。
              </Empty>
            ) : (
              <table className="table">
                <thead>
                  <tr>
                    <th style={{ width: 36 }} />
                    <th>文档</th>
                    <th>切片数</th>
                    <th>Document ID</th>
                  </tr>
                </thead>
                <tbody>
                  {stagedDocuments.map(row => (
                    <tr key={row.id}>
                      <td>
                        <input type="checkbox"
                               checked={selected.includes(row.id)}
                               onChange={event => setSelected(event.target.checked
                                 ? [...selected, row.id]
                                 : selected.filter(id => id !== row.id))} />
                      </td>
                      <td>{row.name}</td>
                      <td className="num">{row.chunks || '—'}</td>
                      <td className="mono small muted">{row.id}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        {!profile && (
          <div className="row" style={{ marginTop: 12, color: 'var(--warn)' }}>
            <AlertTriangle size={15} /> 至少选择一个写入目标。
          </div>
        )}
        {profile && profile !== 'full' && (
          <p className="field__hint" style={{ marginTop: 12 }}>
            当前组合对应配置：<Badge tone="accent">{profile}</Badge>
            {profile === 'vectors' && ' — 只写向量，跳过实体抽取，更快。'}
            {profile === 'graph' && ' — 只写图谱，不支持向量检索（可后续补建向量）。'}
            {profile === 'archive' && ' — 仅归档，不建立索引。'}
          </p>
        )}
      </Card>

      <ServiceNotice unavailable={ingestUnavailable ? ['ingest'] : []}
                     action="最近入库记录可能不完整，入库可以稍后重试" />
      <DomainUsageCard domain="ingest" load={fetchIngestUsage}
                       hint="实体抽取与向量化的消耗，不含切分。" />

      <IngestJobList jobs={jobs.data?.jobs ?? []} loading={jobs.isLoading}
                     onDelete={docId => {
                       deleteIndexedDocument(docId)
                         .then(() => {
                           toast('已删除文档及其索引', 'ok')
                           queryClient.invalidateQueries({ queryKey: ['jobs', 'ingest'] })
                         })
                         .catch(error => toast((error as Error).message, 'error'))
                     }} />

      <div className="row" style={{ marginTop: 14 }}>
        <button className="btn" onClick={() => setSettingsGroup('ingest-model')}>
          <Settings2 size={14} /> 入库设置
        </button>
        <span className="field__hint">
          上次入库时间：{jobs.data?.jobs[0]
            ? formatTime(jobs.data.jobs[0].created_at) : '—'}
        </span>
      </div>

      {settingsGroup && (
        <SettingsPanel initialGroup={settingsGroup}
                       onClose={() => setSettingsGroup(null)} />
      )}
    </>
  )
}

function TargetSwitch({ title, enabled, disabled, onToggle, unavailable }: {
  title: string
  enabled: boolean
  disabled?: boolean
  onToggle: (value: boolean) => void
  unavailable?: string
}) {
  return (
    <div className="stack" style={{ gap: 6 }}>
      <label className="checkbox">
        <input type="checkbox" checked={enabled} disabled={disabled}
               onChange={event => onToggle(event.target.checked)} />
        <span className="checkbox__body">
          <span className="checkbox__title">{title}</span>
          {unavailable && (
            <span className="checkbox__hint" style={{ color: 'var(--danger)' }}>
              {unavailable.slice(0, 160)}
            </span>
          )}
        </span>
      </label>
      {enabled && <Badge tone="ok">已启用</Badge>}
    </div>
  )
}
