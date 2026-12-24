import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Play, Square } from 'lucide-react'
import { fetchServices, startService, stopService } from '../api/endpoints'
import type { ServiceRow } from '@rag-workbench/ui'
import { useAppStore } from '../store'
import { Badge } from '@rag-workbench/ui'

/**
 * Start / stop for the two services.
 *
 * These buttons only run a process; nothing here reads or changes anything
 * inside a service. Three states have to stay distinguishable to the operator:
 * what this control plane started (stop it), what was started elsewhere (look,
 * don't touch), and what is not running (start it).
 */
const STATE: Record<ServiceRow['status'], { text: string; tone: 'ok' | 'warn' | 'danger' }> = {
  running: { text: '运行中（本进程管理）', tone: 'ok' },
  external: { text: '运行中（外部启动）', tone: 'warn' },
  stopped: { text: '未运行', tone: 'danger' },
}

function Row({ service }: { service: ServiceRow }) {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const refresh = () => queryClient.invalidateQueries({ queryKey: ['services'] })

  const start = useMutation({
    mutationFn: () => startService(service.name),
    onSuccess: result => {
      toast(result.error ? `${service.label}已启动，但健康检查未通过` : `${service.label}已启动`,
            result.error ? 'error' : 'ok')
      refresh()
    },
    onError: (error: Error) => toast(error.message, 'error'),
  })

  const stop = useMutation({
    mutationFn: (force: boolean) => stopService(service.name, force),
    onSuccess: () => { toast(`${service.label}已停止`, 'ok'); refresh() },
    onError: (error: Error) => toast(error.message, 'error'),
  })

  const running = service.status !== 'stopped'
  const cancellable = service.busy > 0
  const stopLabel = cancellable
    ? `停止${service.label}（取消 ${service.busy} 个任务）`
    : `停止${service.label}`

  const onStop = () => {
    if (cancellable && !window.confirm(
      `${service.label}还有 ${service.busy} 个任务在运行，停止会取消它们。继续？`)) {
      return
    }
    stop.mutate(cancellable)
  }

  return (
    <div className="row" style={{ justifyContent: 'space-between', gap: 12 }}>
      <span className="row" style={{ gap: 8 }}>
        <Badge tone={STATE[service.status].tone}>{STATE[service.status].text}</Badge>
        <span>{service.label}</span>
        {service.pid != null && <span className="small muted">pid {service.pid}</span>}
      </span>
      {service.status === 'external' ? (
        <span className="small muted" title="由外部进程启动，中台只能观察">
          中台只能观察
        </span>
      ) : running ? (
        <button className="btn" onClick={onStop} disabled={stop.isPending}>
          <Square size={14} /> {stopLabel}
        </button>
      ) : (
        <button className="btn" onClick={() => start.mutate()} disabled={start.isPending}>
          <Play size={14} /> 启动{service.label}
        </button>
      )}
    </div>
  )
}

export function ServiceControls() {
  const query = useQuery({
    queryKey: ['services'],
    queryFn: fetchServices,
    refetchInterval: 3000,
  })
  // A page must survive an answer it did not expect: the service list is an
  // operator convenience, and a malformed body here would otherwise blank the
  // whole Overview page.
  const rows = query.data?.services
  if (!Array.isArray(rows)) return null
  return (
    <div className="stack" style={{ gap: 8 }}>
      {rows.map(service => (
        <Row key={service.name} service={service} />
      ))}
    </div>
  )
}
