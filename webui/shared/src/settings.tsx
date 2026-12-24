/**
 * The declarative settings form, shared by the split and ingest apps.
 *
 * Every group is a list of field specs, so validation ranges, reset and save
 * behave the same everywhere and the range a service enforces is visible next
 * to the input. Each app supplies its own group table and its own `fetch`
 * functions: the split app talks to `rag-split`, the ingest app to `rag-ingest`,
 * and both serve `/v1/settings/{group}` from their own ledger.
 */
import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { RotateCcw, Save } from 'lucide-react'
import { Card, Empty } from './ui'
import { useAppStore } from './store'

export interface FieldSpec {
  key: string
  label: string
  type: 'number' | 'text' | 'bool' | 'select'
  hint?: string
  min?: number
  max?: number
  options?: { value: string; label: string }[]
}

export interface GroupSpec {
  id: string
  title: string
  hint: string
  fields: FieldSpec[]
}

export interface GroupSettings {
  group: string
  values: Record<string, unknown>
}

export interface SettingsApi {
  /** The resolved values of one group. */
  fetch: (group: string) => Promise<GroupSettings>
  save: (group: string, values: Record<string, unknown>) => Promise<GroupSettings>
  reset: (group: string) => Promise<GroupSettings>
}

export function SettingsGroupForm({ spec, api }: { spec: GroupSpec; api: SettingsApi }) {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const query = useQuery({
    queryKey: ['settings', spec.id],
    queryFn: () => api.fetch(spec.id),
  })
  const [draft, setDraft] = useState<Record<string, unknown>>({})
  const [dirty, setDirty] = useState(false)

  useEffect(() => {
    if (query.data) {
      setDraft(query.data.values)
      setDirty(false)
    }
  }, [query.data])

  const save = useMutation({
    mutationFn: () => api.save(spec.id, draft),
    onSuccess: result => {
      toast('已保存', 'ok')
      setDraft(result.values)
      setDirty(false)
      queryClient.invalidateQueries({ queryKey: ['settings'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  const reset = useMutation({
    mutationFn: () => api.reset(spec.id),
    onSuccess: result => {
      toast('已恢复默认值', 'ok')
      setDraft(result.values)
      setDirty(false)
      queryClient.invalidateQueries({ queryKey: ['settings'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  function change(key: string, value: unknown) {
    setDraft(current => ({ ...current, [key]: value }))
    setDirty(true)
  }

  return (
    <Card title={spec.title}
          hint={spec.hint}
          actions={
            <>
              <button className="btn" disabled={reset.isPending}
                      onClick={() => reset.mutate()}>
                <RotateCcw size={14} /> 恢复默认
              </button>
              <button className="btn btn--primary" disabled={!dirty || save.isPending}
                      onClick={() => save.mutate()}>
                <Save size={14} /> 保存
              </button>
            </>
          }>
      {query.isLoading ? <Empty>加载中…</Empty>
        : query.isError ? <Empty>{(query.error as Error).message}</Empty>
          : (
            <div className="grid grid--2">
              {spec.fields.map(field => (
                <RenderField key={field.key} spec={field}
                             value={draft[field.key]}
                             onChange={value => change(field.key, value)} />
              ))}
            </div>
          )}
    </Card>
  )
}

function RenderField({ spec, value, onChange }: {
  spec: FieldSpec
  value: unknown
  onChange: (value: unknown) => void
}) {
  if (spec.type === 'bool') {
    return (
      <label className="checkbox">
        <input type="checkbox" checked={Boolean(value)}
               onChange={event => onChange(event.target.checked)} />
        <span className="checkbox__body">
          <span className="checkbox__title">{spec.label}</span>
          {spec.hint && <span className="checkbox__hint">{spec.hint}</span>}
        </span>
      </label>
    )
  }
  if (spec.type === 'select') {
    return (
      <label className="field">
        <span className="field__label">{spec.label}</span>
        <select className="select" value={String(value ?? '')}
                onChange={event => onChange(event.target.value)}>
          {spec.options?.map(option => (
            <option key={option.value} value={option.value}>{option.label}</option>
          ))}
        </select>
        {spec.hint && <span className="field__hint">{spec.hint}</span>}
      </label>
    )
  }
  return (
    <label className="field">
      <span className="field__label">{spec.label}</span>
      <input
        className="input"
        type={spec.type === 'number' ? 'number' : 'text'}
        min={spec.min}
        max={spec.max}
        value={String(value ?? '')}
        onChange={event => onChange(spec.type === 'number'
          ? Number(event.target.value)
          : event.target.value)}
      />
      {spec.hint && <span className="field__hint">{spec.hint}</span>}
    </label>
  )
}
