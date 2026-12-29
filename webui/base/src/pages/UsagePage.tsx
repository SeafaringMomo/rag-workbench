import { useQuery } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { fetchUsage } from '../api/endpoints'
import type { UsageDomain } from '@rag-workbench/ui'
import { Card, Empty, formatTime } from '@rag-workbench/ui'

/** Fixed order so the table does not reshuffle as domains gain rows. */
const DOMAIN_LABELS: { key: UsageDomain; label: string }[] = [
  { key: 'split', label: '切分' },
  { key: 'ingest', label: '入库' },
  { key: 'chat', label: '问答' },
  { key: 'other', label: '其他' },
]

/** The ledger view: per-model totals and the most recent calls. */
export default function UsagePage() {
  const usage = useQuery({ queryKey: ['usage'], queryFn: () => fetchUsage() })

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Token 用量</h1>
          <p>所有模型调用的本地账本，按切分 / 入库 / 问答三个域分别统计。</p>
        </div>
        <button className="btn" onClick={() => usage.refetch()}>
          <RefreshCw size={14} /> 刷新
        </button>
      </header>

      <div className="grid grid--3">
        <Stat title="调用次数" value={usage.data?.calls ?? '—'} />
        <Stat title="输入 tokens" value={usage.data?.input_tokens ?? '—'} />
        <Stat title="输出 tokens" value={usage.data?.output_tokens ?? '—'} />
      </div>

      <Card title="按域" hint="三个域合计等于总量；历史记录归入 other。">
        <table className="table">
          <thead>
            <tr>
              <th>域</th>
              <th className="num">调用</th>
              <th className="num">输入 tokens</th>
              <th className="num">输出 tokens</th>
              <th className="num">合计</th>
            </tr>
          </thead>
          <tbody>
            {DOMAIN_LABELS.map(({ key, label }) => {
              const totals = usage.data?.domains?.[key]
              return (
                <tr key={key}>
                  <td>{label}</td>
                  <td className="num">{totals?.calls ?? 0}</td>
                  <td className="num">{(totals?.input_tokens ?? 0).toLocaleString('zh-CN')}</td>
                  <td className="num">{(totals?.output_tokens ?? 0).toLocaleString('zh-CN')}</td>
                  <td className="num">{(totals?.total_tokens ?? 0).toLocaleString('zh-CN')}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </Card>

      <Card title="按模型">
        {usage.isLoading ? <Empty>加载中…</Empty>
          : (usage.data?.models.length ?? 0) === 0 ? <Empty>还没有调用记录。</Empty>
            : (
              <table className="table">
                <thead>
                  <tr>
                    <th>模型</th>
                    <th className="num">调用</th>
                    <th className="num">成功</th>
                    <th className="num">tokens</th>
                  </tr>
                </thead>
                <tbody>
                  {usage.data!.models.map(row => (
                    <tr key={row.model}>
                      <td className="mono">{row.model}</td>
                      <td className="num">{row.calls}</td>
                      <td className="num">{row.successes}</td>
                      <td className="num">{row.total_tokens}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
      </Card>

      <Card title="最近调用">
        {(usage.data?.recent.length ?? 0) === 0 ? <Empty>暂无记录。</Empty> : (
          <table className="table">
            <thead>
              <tr>
                <th>时间</th>
                <th>模型</th>
                <th>任务</th>
                <th className="num">输入</th>
                <th className="num">输出</th>
                <th className="num">耗时</th>
              </tr>
            </thead>
            <tbody>
              {usage.data!.recent.map((row, index) => (
                <tr key={index}>
                  <td className="small muted">{formatTime(row.created_at)}</td>
                  <td className="mono small">{row.model}</td>
                  <td className="small">
                    {row.task}
                    {!row.success && (
                      <span style={{ color: 'var(--danger)' }}> · 失败</span>
                    )}
                  </td>
                  <td className="num">{row.input_tokens}</td>
                  <td className="num">{row.output_tokens}</td>
                  <td className="num">{row.latency_ms} ms</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  )
}

function Stat({ title, value }: { title: string; value: string | number }) {
  return (
    <Card title={title}>
      <div style={{ fontSize: 24, fontWeight: 660, fontVariantNumeric: 'tabular-nums' }}>
        {typeof value === 'number' ? value.toLocaleString('zh-CN') : value}
      </div>
    </Card>
  )
}
