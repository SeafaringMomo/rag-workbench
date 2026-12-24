import { useEffect, useRef } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Coins } from 'lucide-react'
import type { Job, UsageTotals } from './types'
import { Card, Empty } from './ui'

/**
 * The model cost of one step, shown on that step's page.
 *
 * The ledger records a domain per model call (see `rag_core.usage_scope`), so
 * this is the cost of *splitting* or *ingesting*, not of the whole workbench —
 * the two are reported separately because they are spent at different times and
 * for different reasons.
 *
 * `load` is supplied by the hosting app: each service serves `/v1/usage/summary`
 * from its *own* ledger, so the caller narrows that answer to its domain. A
 * component that fetched a fixed path would reach the wrong host from the split
 * and ingest apps.
 */
export function DomainUsageCard({ domain, hint, load }: {
  domain: string
  hint?: string
  load: () => Promise<UsageTotals>
}) {
  const usage = useQuery({
    queryKey: ['usage-summary', domain],
    queryFn: load,
    refetchInterval: 15000,
  })
  const totals = usage.data

  return (
    <Card title="本域 Token 用量" hint={hint}>
      {usage.isLoading ? <Empty>加载中…</Empty>
        : usage.isError ? <Empty>{(usage.error as Error).message}</Empty>
          : (
            <div className="grid grid--3">
              <Metric label="调用次数" value={totals?.calls ?? 0} />
              <Metric label="输入 tokens" value={totals?.input_tokens ?? 0} />
              <Metric label="输出 tokens" value={totals?.output_tokens ?? 0} />
            </div>
          )}
      <p className="field__hint" style={{ marginTop: 10 }}>
        <Coins size={13} /> 切分与入库分别记账；完整明细见基座的「Token 用量」页。
      </p>
    </Card>
  )
}

function Metric({ label, value }: { label: string; value: number }) {
  return (
    <div>
      <div className="small muted">{label}</div>
      <div style={{ fontSize: 20, fontWeight: 660, fontVariantNumeric: 'tabular-nums' }}>
        {value.toLocaleString('zh-CN')}
      </div>
    </div>
  )
}

// Must match the backend's JOB_TERMINAL (`rag_core/usage_store.py`).
const TERMINAL = new Set(['completed', 'partial', 'failed', 'cancelled'])

/**
 * Refresh the usage views when a run finishes.
 *
 * "Finished" is the transition, not the state: a page that opened on an
 * already-completed list must not refetch every mount, and a job that is
 * simply still running must not refetch on each poll.
 */
export function useRefreshUsageOnCompletion(jobs: Job[] | undefined) {
  const queryClient = useQueryClient()
  const previous = useRef<Map<string, string>>(new Map())

  useEffect(() => {
    if (!jobs) return
    const now = new Map(jobs.map(job => [job.id, job.status]))
    let finished = false
    for (const [id, status] of now) {
      const before = previous.current.get(id)
      if (before && !TERMINAL.has(before) && TERMINAL.has(status)) {
        finished = true
      }
    }
    previous.current = now
    if (finished) {
      queryClient.invalidateQueries({ queryKey: ['usage'] })
      queryClient.invalidateQueries({ queryKey: ['usage-summary'] })
    }
  }, [jobs, queryClient])
}
