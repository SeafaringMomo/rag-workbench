import { FileText, Trash2 } from 'lucide-react'
import type { Job } from '@rag-workbench/ui'
import { Badge, Empty, Progress, formatTime } from '@rag-workbench/ui'

/** Ingest jobs with their per-document steps; deleting one removes its index. */
export default function IngestJobList({ jobs, loading, onDelete }: {
  jobs: Job[]
  loading: boolean
  onDelete: (docId: string) => void
}) {
  if (loading) return <div className="card"><Empty>加载中…</Empty></div>
  if (jobs.length === 0) {
    return (
      <div className="card">
        <h2 className="card__title">入库记录</h2>
        <Empty>还没有入库记录。</Empty>
      </div>
    )
  }

  return (
    <div className="card">
      <div className="card__head">
        <div>
          <h2 className="card__title">入库记录</h2>
          <p className="card__hint">按文档记录各存储的写入结果。</p>
        </div>
      </div>
      <div className="stack">
        {jobs.map(job => {
          const profile = String((job.params as { profile?: string }).profile ?? '')
          return (
            <article className="chunk" key={job.id}>
              <div className="chunk__head">
                <span className="row" style={{ gap: 8 }}>
                  <Badge tone="accent">{profile || 'ingest'}</Badge>
                  <StatusBadge job={job} />
                  <span>{formatTime(job.created_at)}</span>
                  {Boolean(job.usage?.total_tokens) && (
                    <span className="small muted">
                      {job.usage!.total_tokens.toLocaleString('zh-CN')} tokens
                    </span>
                  )}
                </span>
                <span className="small muted">{job.message || job.error || ''}</span>
              </div>
              {job.items.map(item => (
                <div key={item.id} style={{ marginTop: 8 }}>
                  <div className="row row--between">
                    <span className="row" style={{ gap: 6 }}>
                      <FileText size={13} /> {item.filename || item.doc_id}
                    </span>
                    <span className="row" style={{ gap: 6 }}>
                      <span className="small muted">#{item.doc_id}</span>
                      <button className="btn btn--ghost btn--icon" title="删除文档及索引"
                              onClick={() => {
                                if (window.confirm(`删除 ${item.filename || item.doc_id} 及其索引？`)) {
                                  onDelete(item.doc_id)
                                }
                              }}>
                        <Trash2 size={14} />
                      </button>
                    </span>
                  </div>
                  {item.progress_total > 0 && (
                    <Progress done={item.progress_done} total={item.progress_total} />
                  )}
                  {item.error && (
                    <p className="small" style={{ color: 'var(--danger)', margin: '4px 0 0' }}>
                      {item.error.slice(0, 300)}
                    </p>
                  )}
                </div>
              ))}
              {job.steps && job.steps.length > 0 && (
                <div className="job-steps" style={{ marginTop: 10 }}>
                  {job.steps.map(step => (
                    <span key={`${step.doc_id}-${step.key}`}
                          className={`step step--${step.status}`}
                          title={step.message}>
                      {step.key}{step.message ? ` · ${step.message.slice(0, 40)}` : ''}
                    </span>
                  ))}
                </div>
              )}
            </article>
          )
        })}
      </div>
    </div>
  )
}

function StatusBadge({ job }: { job: Job }) {
  if (job.status === 'failed') return <Badge tone="danger">失败</Badge>
  if (job.status === 'partial') return <Badge tone="warn">部分完成</Badge>
  if (job.status === 'completed') return <Badge tone="ok">已完成</Badge>
  return <Badge tone="accent">进行中</Badge>
}
