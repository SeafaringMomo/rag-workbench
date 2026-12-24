/** Small presentational primitives shared by every page. */
import { clsx } from 'clsx'
import type { ReactNode } from 'react'
import { X } from 'lucide-react'

export function Card({ title, hint, actions, children, className }: {
  title?: ReactNode
  hint?: ReactNode
  actions?: ReactNode
  children: ReactNode
  className?: string
}) {
  return (
    <section className={clsx('card', className)}>
      {(title || actions) && (
        <header className="card__head">
          <div>
            {title && <h2 className="card__title">{title}</h2>}
            {hint && <p className="card__hint">{hint}</p>}
          </div>
          {actions && <div className="row">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  )
}

export function Field({ label, hint, children }: {
  label: ReactNode
  hint?: ReactNode
  children: ReactNode
}) {
  return (
    <label className="field">
      <span className="field__label">{label}</span>
      {children}
      {hint && <span className="field__hint">{hint}</span>}
    </label>
  )
}

export function Toggle({ checked, onChange, title, hint, disabled }: {
  checked: boolean
  onChange: (value: boolean) => void
  title: ReactNode
  hint?: ReactNode
  disabled?: boolean
}) {
  return (
    <label className="checkbox">
      <input type="checkbox" checked={checked} disabled={disabled}
             onChange={event => onChange(event.target.checked)} />
      <span className="checkbox__body">
        <span className="checkbox__title">{title}</span>
        {hint && <span className="checkbox__hint">{hint}</span>}
      </span>
    </label>
  )
}

export function Badge({ tone = 'plain', children }: {
  tone?: 'plain' | 'ok' | 'warn' | 'danger' | 'accent'
  children: ReactNode
}) {
  return <span className={clsx('badge', tone !== 'plain' && `badge--${tone}`)}>{children}</span>
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>
}

export function Progress({ done, total }: { done: number; total: number }) {
  const percent = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0
  return (
    <div className="progress" role="progressbar" aria-valuenow={percent}
         aria-valuemin={0} aria-valuemax={100}>
      <div className="progress__bar" style={{ width: `${percent}%` }} />
    </div>
  )
}

export function formatBytes(bytes: number): string {
  if (!bytes) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const exponent = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)))
  return `${(bytes / 1024 ** exponent).toFixed(exponent === 0 ? 0 : 1)} ${units[exponent]}`
}

export function formatTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value.includes('T') ? value : value.replace(' ', 'T') + 'Z')
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

/**
 * A panel that slides over the page from the right.
 *
 * Settings used to be a route in the base shell; a child app has no such route,
 * and a gear icon that navigated away would lose the file the user had picked.
 * A drawer keeps the page's state while the group is edited. It closes on the
 * backdrop and on Escape, so it never traps the page.
 */
export function Drawer({ open, title, hint, onClose, children }: {
  open: boolean
  title: ReactNode
  hint?: ReactNode
  onClose: () => void
  children: ReactNode
}) {
  if (!open) return null
  return (
    <div className="drawer-backdrop" onClick={onClose} role="presentation">
      <aside className="drawer" role="dialog" aria-modal="true"
             aria-label={typeof title === 'string' ? title : undefined}
             onClick={event => event.stopPropagation()}>
        <header className="drawer__head">
          <div>
            <h2 className="drawer__title">{title}</h2>
            {hint && <p className="card__hint">{hint}</p>}
          </div>
          <button type="button" className="btn btn--ghost btn--icon" title="关闭"
                  onClick={onClose}>
            <X size={16} />
          </button>
        </header>
        <div className="drawer__body">{children}</div>
      </aside>
    </div>
  )
}
