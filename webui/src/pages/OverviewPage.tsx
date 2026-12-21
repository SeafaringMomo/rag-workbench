import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import {
  Database, FileText, MessagesSquare, RefreshCw, Save,
} from 'lucide-react'
import {
  checkHealth, fetchConfig, fetchHealth, fetchJobsWithAvailability,
  fetchUsage, saveModelSelection,
} from '../api/endpoints'
import type { HealthReport, ServiceHealth } from '../api/types'
import { useAppStore } from '../store'
import { Badge, Card, Empty, formatTime } from '../components/ui'
import { ServiceNotice } from '../components/ServiceNotice'

/** Landing page: where the pipeline stands, and the two ways into it. */
export default function OverviewPage() {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const config = useQuery({ queryKey: ['config'], queryFn: fetchConfig })
  const usage = useQuery({ queryKey: ['usage-summary'], queryFn: fetchUsage })
  const jobs = useQuery({
    queryKey: ['jobs', 'all'],
    queryFn: () => fetchJobsWithAvailability(undefined, 8),
    refetchInterval: 5000,
  })
  const unavailable = jobs.data?.unavailable ?? []
  // The health probe is expensive (it calls every model and both stores), so it
  // runs on demand and is cached by the server for `health_cache_seconds`.
  const health = useQuery({
    queryKey: ['health'],
    queryFn: fetchHealth,
    retry: 0,
    staleTime: 60_000,
  })

  const active = (jobs.data?.jobs ?? []).filter(job =>
    job.status === 'running' || job.status === 'queued')

  return (
    <>
      <header className="page-head">
        <div>
          <h1>总览</h1>
          <p>流程分两步：先切分并保存到本地，再选择写入哪些存储。</p>
        </div>
        <div className="row">
          <Link className="btn btn--primary" to="/split">
            <FileText size={15} /> 开始切分
          </Link>
          <Link className="btn" to="/ingest">
            <Database size={15} /> 去入库
          </Link>
        </div>
      </header>

      <div className="grid grid--2">
        <ModelSelection config={config.data} />

        <Card title="Token 用量" hint="全部任务的累计值；切分与入库分别记账。">
          <div className="row row--between">
            <span className="row"><MessagesSquare size={15} /> {usage.data?.calls ?? '—'} 次调用</span>
            <Badge tone="accent">{usage.data?.total_tokens ?? 0} tokens</Badge>
          </div>
          <p className="field__hint" style={{ marginTop: 8 }}>
            成功 {usage.data?.successes ?? 0} / {usage.data?.calls ?? 0}
          </p>
          <div className="stack" style={{ gap: 6, marginTop: 10 }}>
            <UsageLine label="切分" totals={usage.data?.domains?.split} />
            <UsageLine label="入库" totals={usage.data?.domains?.ingest} />
          </div>
        </Card>
      </div>

      <Card
        title="服务连通状态"
        hint="模型逐个调用一次；Milvus / MinIO 走一次探测。结果由服务端缓存。"
        actions={
          <button className="btn" disabled={health.isFetching}
                  onClick={() => {
                    checkHealth()
                      .then(() => {
                        toast('连接检测完成', 'ok')
                        queryClient.invalidateQueries({ queryKey: ['health'] })
                      })
                      .catch(error => toast((error as Error).message, 'error'))
                  }}>
            <RefreshCw size={14} /> 重新检测
          </button>
        }
      >
        {health.isLoading ? <Empty>检测中…</Empty>
          : health.isError ? <Empty>{(health.error as Error).message}</Empty>
            : <HealthTable report={health.data!} />}
      </Card>

      <Card title="最近任务" hint={active.length > 0 ? `${active.length} 个进行中` : '当前没有运行中的任务'}>
        <ServiceNotice unavailable={unavailable}
                       action="这些任务的进度暂时看不到" />
        {(jobs.data?.jobs.length ?? 0) === 0 ? (
          <Empty>还没有任务记录。</Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th>类型</th>
                <th>状态</th>
                <th>文档</th>
                <th>消息</th>
                <th>时间</th>
              </tr>
            </thead>
            <tbody>
              {jobs.data!.jobs.map(job => (
                <tr key={job.id}>
                  <td><Badge tone="accent">{job.kind}</Badge></td>
                  <td>
                    <Badge tone={job.status === 'failed' ? 'danger'
                      : job.status === 'completed' ? 'ok' : 'warn'}>
                      {job.status}
                    </Badge>
                  </td>
                  <td className="small">{job.items.map(item => item.filename).join('、') || '—'}</td>
                  <td className="small muted">{(job.message || job.error || '').slice(0, 80)}</td>
                  <td className="small muted">{formatTime(job.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  )
}

/**
 * One domain's share of the total, under the overall figure.
 *
 * A domain with no calls is absent from `domains` rather than zeroed, so the
 * line renders "—" instead of claiming a measured zero.
 */
function UsageLine({ label, totals }: {
  label: string
  totals?: { calls: number; total_tokens: number }
}) {
  return (
    <div className="row row--between small">
      <span className="muted">{label}</span>
      <span>
        {totals ? `${totals.total_tokens} tokens · ${totals.calls} 次` : '—'}
      </span>
    </div>
  )
}

/** Chat / embedding model choice, persisted through `/api/settings/models`. */
function ModelSelection({ config }: { config?: import('../api/types').AppConfig }) {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const [chat, setChat] = useState('')
  const [embedding, setEmbedding] = useState('')
  const [dirty, setDirty] = useState(false)

  useEffect(() => {
    if (!config) return
    setChat(config.chat_model)
    setEmbedding(config.embedding_model)
    setDirty(false)
  }, [config])

  const save = useMutation({
    mutationFn: () => saveModelSelection(chat, embedding),
    onSuccess: () => {
      toast('模型选择已保存', 'ok')
      setDirty(false)
      queryClient.invalidateQueries({ queryKey: ['config'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  // The selectors offer exactly what `/api/config` lists, split by role; the
  // server rejects anything else, so the UI must not invent names.
  const models = config?.models ?? []
  const chats = models.filter(model => model.api_style.toLowerCase() === 'chat')
  const embeddings = models.filter(model => model.api_style.toLowerCase() === 'embedding')

  return (
    <Card
      title="模型"
      hint="保存后立即用于问答与入库；MinerU 见设置页。"
      actions={
        <button className="btn btn--primary" disabled={!dirty || save.isPending}
                onClick={() => save.mutate()}>
          <Save size={14} /> 保存
        </button>
      }
    >
      <div className="stack" style={{ gap: 10 }}>
        <label className="field">
          <span className="field__label">问答模型</span>
          <select className="select" value={chat}
                  onChange={event => {
                    setChat(event.target.value)
                    setDirty(true)
                  }}>
            {!chats.some(model => model.name === chat) && chat && (
              <option value={chat}>{chat}（当前）</option>
            )}
            {chats.map(model => (
              <option key={model.name} value={model.name}>{model.name}</option>
            ))}
          </select>
        </label>
        <label className="field">
          <span className="field__label">向量模型</span>
          <select className="select" value={embedding}
                  onChange={event => {
                    setEmbedding(event.target.value)
                    setDirty(true)
                  }}>
            {!embeddings.some(model => model.name === embedding) && embedding && (
              <option value={embedding}>{embedding}（当前）</option>
            )}
            {embeddings.map(model => (
              <option key={model.name} value={model.name}>{model.name}</option>
            ))}
          </select>
        </label>
        <span className="small muted">
          MinerU：{config?.mineru_configured ? '已配置' : '未配置'}
        </span>
      </div>
    </Card>
  )
}

function HealthTable({ report }: { report: HealthReport }) {
  return (
    <div className="stack" style={{ gap: 10 }}>
      <div className="row row--wrap">
        {report.services.map(service => (
          <StatusPill key={service.name} service={service} />
        ))}
      </div>
      {report.models.length > 0 && (
        <table className="table">
          <thead>
            <tr>
              <th>模型</th>
              <th>类别</th>
              <th>状态</th>
              <th className="num">延迟</th>
            </tr>
          </thead>
          <tbody>
            {report.models.map(model => (
              <tr key={model.name}>
                <td className="mono small">{model.name}</td>
                <td className="small muted">{model.category}</td>
                <td>
                  <Badge tone={model.status === 'connected' ? 'ok' : 'danger'}>
                    {model.status === 'connected' ? '可用' : '不可用'}
                  </Badge>
                  {model.error && (
                    <div className="small" style={{ color: 'var(--danger)' }}>
                      {model.error.slice(0, 120)}
                    </div>
                  )}
                </td>
                <td className="num small">{model.latency_ms} ms</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

/**
 * One service. `local` means the plane runs in this process: nothing was
 * probed, so it is neither available nor unavailable — calling it either
 * would be a claim about a service that does not exist.
 */
function StatusPill({ service }: { service: ServiceHealth }) {
  if (service.status === 'local') {
    return (
      <span className="step" title="本进程内运行">
        <Badge>本进程</Badge> {service.name}
      </span>
    )
  }
  const ok = service.status === 'connected'
  return (
    <span className="step" title={service.error}>
      <Badge tone={ok ? 'ok' : 'danger'}>{ok ? '可用' : '不可用'}</Badge> {service.name}
    </span>
  )
}
