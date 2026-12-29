import { AlertTriangle } from 'lucide-react'
import { useAppStore } from './store'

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

/**
 * The toast stack every app renders once.
 *
 * Toasts were the base shell's; the child apps now toast their own failures,
 * and a child runs in its own document, so each app needs the same stack. It
 * lives here so three copies of the same markup cannot drift.
 */
export function ToastStack() {
  const toasts = useAppStore(state => state.toasts)
  return (
    <div className="toasts">
      {toasts.map(item => (
        <div key={item.id} className={`toast toast--${item.tone}`}
             onClick={() => useAppStore.getState().dismiss(item.id)}
             role="status">
          {item.message}
        </div>
      ))}
    </div>
  )
}
