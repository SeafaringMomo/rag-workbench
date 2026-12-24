import { useEffect, useRef } from 'react'
import { AlertTriangle } from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import type { Job } from '@rag-workbench/ui'

/**
 * The labels a service name gets in the UI.
 *
 * `X-Unavailable-Services` names the service, not the page: `split` is the
 * process that does the splitting, which the page calls 切分服务.
 */
const SERVICE_LABELS: Record<string, string> = {
  split: '切分服务',
  ingest: '入库服务',
  control: '中台',
}

export function serviceLabel(name: string): string {
  return SERVICE_LABELS[name] ?? name
}

/**
 * A service that did not answer, said once, without blocking the page.
 *
 * The job list still renders whatever the other services returned; this only
 * explains which page's history is incomplete.
 */
export function ServiceNotice({ unavailable, action }: {
  unavailable: string[]
  action?: string
}) {
  if (unavailable.length === 0) return null
  return (
    <div className="notice notice--warn" role="status">
      <AlertTriangle size={15} className="notice__icon" />
      <span>
        {unavailable.map(name => `${serviceLabel(name)}未连接`).join('，')}
        {action ? `：${action}` : '。'}
      </span>
    </div>
  )
}

// Must match the backend's JOB_TERMINAL (core/usage_store.py).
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
