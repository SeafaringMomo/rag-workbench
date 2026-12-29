import { Download, FileText, ListChecks, MessagesSquare } from 'lucide-react'
import type { Job } from '@rag-workbench/ui'
import { Badge, Empty, formatTime } from '@rag-workbench/ui'

/**
 * The split page's job list. Each finished row is also a shortcut into the
 * slice preview and the two downloads, so a batch does not need a second page.
 */
export default function SplitJobList({ jobs, loading, activeDocId, onSelect, onDownloadChunks, onDownloadQa }: {
  jobs: Job[]
  loading: boolean
  activeDocId: string | null
  onSelect: (docId: string) => void
  onDownloadChunks: (docId: string) => void
  onDownloadQa: (docId: string) => void
}) {
  if (loading) return <div className="card"><Empty>加载中…</Empty></div>
  if (jobs.length === 0) {
    return (
      <div className="card">
        <h2 className="card__title">最近切分</h2>
        <Empty>还没有切分记录。选择文件后点击「开始切分」。</Empty>
      </div>
    )
  }

  return (
    <div className="card">
      <div className="card__head">
        <div>
          <h2 className="card__title">最近切分</h2>
          <p className="card__hint">切分完成的文档可直接预览切片、下载切片包或问答对。</p>
        </div>
      </div>
      <table className="table">
        <thead>
          <tr>
            <th>文档</th>
            <th>切分方式</th>
            <th>状态</th>
            <th>切片</th>
            <th className="num">本次 tokens</th>
            <th>时间</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {jobs.map(job => {
            const item = job.items[0]
            const params = job.params as {
              chunker?: string; qa_pairs?: number; use_mineru?: boolean
            }
            const done = job.status === 'completed' || job.status === 'partial'
            const chunker = params.chunker === 'ai' ? 'AI 辅助' : '迅速'
            return (
              <tr key={job.id}
                  onClick={() => item && onSelect(item.doc_id)}
                  style={{ cursor: item && done ? 'pointer' : 'default' }}>
                <td>
                  <div className="row" style={{ gap: 7 }}>
                    <FileText size={14} />
                    <span>{item?.filename || '—'}</span>
                    {params.use_mineru && <Badge tone="accent">MinerU</Badge>}
                  </div>
                  {item?.error && (
                    <div className="small" style={{ color: 'var(--danger)' }}>
                      {item.error.slice(0, 120)}
                    </div>
                  )}
                </td>
                <td>{chunker}</td>
                <td><StatusBadge job={job} /></td>
                <td className="num">
                  {item && item.progress_total > 0 ? item.progress_total : '—'}
                  {params.qa_pairs ? (
                    <span className="muted small"> · {params.qa_pairs} 对/片</span>
                  ) : null}
                </td>
                <td className="num small">
                  {job.usage?.total_tokens
                    ? job.usage.total_tokens.toLocaleString('zh-CN')
                    : <span className="muted">—</span>}
                </td>
                <td className="small muted">{formatTime(job.created_at)}</td>
                <td>
                  {done && item && (
                    <div className="row" style={{ gap: 4 }}>
                      <button className="btn btn--ghost btn--icon" title="预览切片"
                              onClick={event => {
                                event.stopPropagation()
                                onSelect(item.doc_id)
                              }}>
                        <ListChecks size={15} />
                      </button>
                      <button className="btn btn--ghost btn--icon" title="下载切片包"
                              onClick={event => {
                                event.stopPropagation()
                                onDownloadChunks(item.doc_id)
                              }}>
                        <Download size={15} />
                      </button>
                      {Boolean(params.qa_pairs) && (
                        <button className="btn btn--ghost btn--icon" title="下载问答对"
                                onClick={event => {
                                  event.stopPropagation()
                                  onDownloadQa(item.doc_id)
                                }}>
                          <MessagesSquare size={15} />
                        </button>
                      )}
                    </div>
                  )}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
      <p className="field__hint" style={{ marginTop: 10 }}>
        {activeDocId ? `当前预览：${activeDocId}` : '点击一行可预览切片。'}
      </p>
    </div>
  )
}

function StatusBadge({ job }: { job: Job }) {
  if (job.status === 'failed') return <Badge tone="danger">失败</Badge>
  if (job.status === 'partial') return <Badge tone="warn">部分完成</Badge>
  if (job.status === 'completed') return <Badge tone="ok">已完成</Badge>
  return <Badge tone="accent">处理中</Badge>
}
