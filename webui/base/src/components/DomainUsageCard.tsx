import { useQuery } from '@tanstack/react-query'
import { Coins } from 'lucide-react'
import { fetchDomainUsage } from '../api/endpoints'
import type { UsageDomain } from '@rag-workbench/ui'
import { Card, Empty } from '@rag-workbench/ui'

/**
 * The model cost of one step, shown on that step's page.
 *
 * The ledger records a domain per model call (see `core/usage_scope`), so this
 * is the cost of *splitting* or *ingesting*, not of the whole workbench — the
 * two are reported separately because they are spent at different times and
 * for different reasons.
 */
export default function DomainUsageCard({ domain, hint }: {
  domain: UsageDomain
  hint?: string
}) {
  const usage = useQuery({
    queryKey: ['usage', domain],
    queryFn: () => fetchDomainUsage(domain),
    refetchInterval: 15000,
  })
  const totals = usage.data?.totals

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
        <Coins size={13} /> 切分与入库分别记账；完整明细见「Token 用量」页。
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
