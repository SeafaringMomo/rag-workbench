import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { NavLink, useNavigate, useParams } from 'react-router-dom'
import { RotateCcw, Save } from 'lucide-react'
import {
  fetchSettingGroup, fetchSettings, resetSettingGroup, saveSettingGroup,
} from '../api/endpoints'
import type { SettingsGroup } from '@rag-workbench/ui'
import { useAppStore } from '../store'
import { Card, Empty } from '@rag-workbench/ui'

interface FieldSpec {
  key: string
  label: string
  type: 'number' | 'text' | 'bool' | 'select'
  hint?: string
  min?: number
  max?: number
  options?: { value: string; label: string }[]
}

interface GroupSpec {
  id: SettingsGroup
  /** Which pipeline stage this group configures; the page groups by it. */
  section: 'split' | 'ingest'
  title: string
  hint: string
  fields: FieldSpec[]
}

const SECTION_LABELS: Record<GroupSpec['section'], string> = {
  split: '切分',
  ingest: '入库',
}

/**
 * Every gear icon lands on a section of this page, so the groups are also the
 * sub-navigation. Field lists are declarative: the page renders them from a
 * spec, which keeps behaviour (validation, reset, save) identical across
 * groups and makes the ranges visible where the service enforces them.
 */
const GROUPS: GroupSpec[] = [
  {
    id: 'chunking',
    section: 'split',
    title: '迅速切分',
    hint: 'LightRAG 的固定 token 切分。长度与重叠都以 token 计。',
    fields: [
      { key: 'chunk_token_size', label: '目标长度（token）', type: 'number',
        min: 64, max: 20000, hint: '单个切片的目标 token 数。' },
      { key: 'chunk_overlap_token_size', label: '重叠（token）', type: 'number',
        min: 0, max: 8000, hint: '相邻切片共享的 token 数。' },
    ],
  },
  {
    id: 'ai-chunking',
    section: 'split',
    title: 'AI 辅助切分',
    hint: '模型识别语义断点，返回原文锚点；服务端在原文中定位后切开。',
    fields: [
      { key: 'model', label: '切分模型', type: 'text', hint: '留空则使用默认对话模型。' },
      { key: 'window_chars', label: '分析窗口（字符）', type: 'number',
        min: 200, max: 20000, hint: '每次送模型的原文窗口大小。' },
      { key: 'max_chars', label: '单片上限（字符）', type: 'number',
        min: 100, max: 20000 },
      { key: 'min_chars', label: '单片下限（字符）', type: 'number',
        min: 0, max: 5000, hint: '相邻断点过近时会合并。' },
      { key: 'workers', label: '并发窗口数', type: 'number', min: 1, max: 16 },
      { key: 'fallback_fixed', label: '失败时回退为迅速切分', type: 'bool' },
    ],
  },
  {
    id: 'qa',
    section: 'split',
    title: '问答对生成',
    hint: '每个切片最多生成 X 对，实际允许少于 X。',
    fields: [
      { key: 'pairs_per_chunk', label: '默认每片问答对', type: 'number', min: 0, max: 20 },
      { key: 'max_pairs_per_chunk', label: '每片上限', type: 'number', min: 1, max: 50 },
      { key: 'model', label: '生成模型', type: 'text', hint: '留空则使用默认对话模型。' },
      { key: 'workers', label: '并发生成数', type: 'number', min: 1, max: 16 },
    ],
  },
  {
    id: 'mineru',
    section: 'split',
    title: 'MinerU 解析',
    hint: '扫描件与复杂版式。解析产物可在切分页下载。',
    fields: [
      { key: 'parse_method', label: '解析方式', type: 'select', options: [
        { value: 'auto', label: '自动' },
        { value: 'txt', label: '文本模式' },
        { value: 'ocr', label: 'OCR 模式' },
      ] },
      { key: 'backend', label: '后端', type: 'select', options: [
        { value: 'pipeline', label: 'pipeline' },
        { value: 'vlm', label: 'vlm' },
      ] },
      { key: 'lang', label: '语言', type: 'text' },
      { key: 'formula_enable', label: '识别公式', type: 'bool' },
      { key: 'table_enable', label: '识别表格', type: 'bool' },
      { key: 'image_analysis', label: '图片理解', type: 'bool' },
      { key: 'timeout', label: '超时（秒）', type: 'number', min: 30, max: 7200 },
      { key: 'fallback', label: '失败时回退本地解析', type: 'bool' },
    ],
  },
  {
    id: 'ingest',
    section: 'ingest',
    title: '入库默认值',
    hint: '入库页的预填名称。LightRAG 的集合名由 workspace 推导，不能任意指定。',
    fields: [
      { key: 'bucket', label: '默认 MinIO Bucket', type: 'text' },
      { key: 'milvus_database', label: '默认 Milvus 数据库', type: 'text' },
      { key: 'milvus_workspace', label: '默认 Milvus Workspace', type: 'text' },
      { key: 'neo4j_database', label: '默认 Neo4j 数据库', type: 'text' },
      { key: 'neo4j_workspace', label: '默认 Neo4j Workspace', type: 'text' },
    ],
  },
]

export default function SettingsPage() {
  const { group } = useParams<{ group?: string }>()
  const navigate = useNavigate()
  const active = GROUPS.find(spec => spec.id === group) ?? GROUPS[0]

  useEffect(() => {
    if (!group) navigate(`/settings/${active.id}`, { replace: true })
  }, [group, active.id, navigate])

  return (
    <>
      <header className="page-head">
        <div>
          <h1>设置</h1>
          <p>修改立即生效，无需重启；删除整组即恢复 .env 默认值。</p>
        </div>
      </header>
      <div className="grid" style={{ gridTemplateColumns: '210px minmax(0, 1fr)' }}>
        {/* Grouped by the pipeline stage they belong to, matching the two
            working pages. A flat list of five groups gave no clue which page a
            setting affects. */}
        <nav className="card" style={{ padding: 10 }}>
          {(['split', 'ingest'] as const).map(section => (
            <div key={section}>
              <div className="nav-group">{SECTION_LABELS[section]}</div>
              {GROUPS.filter(spec => spec.section === section).map(spec => (
                <NavLink key={spec.id} to={`/settings/${spec.id}`}
                         className={({ isActive }) =>
                           `nav-link${isActive ? ' nav-link--active' : ''}`}>
                  {spec.title}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <GroupForm key={active.id} spec={active} />
      </div>
    </>
  )
}

function GroupForm({ spec }: { spec: GroupSpec }) {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const query = useQuery({
    queryKey: ['settings', spec.id],
    queryFn: () => fetchSettingGroup(spec.id),
  })
  const all = useQuery({ queryKey: ['settings'], queryFn: fetchSettings })
  const [draft, setDraft] = useState<Record<string, unknown>>({})
  const [dirty, setDirty] = useState(false)

  // Flatten every group's values into one `{key: value}` map; the model fields
  // only need the names, whatever group they came from.
  const flatSettings = useMemo(() => {
    const flat: Record<string, unknown> = {}
    for (const values of Object.values(all.data ?? {})) {
      Object.assign(flat, values)
    }
    return flat
  }, [all.data])

  useEffect(() => {
    if (query.data) {
      setDraft(query.data.values)
      setDirty(false)
    }
  }, [query.data])

  const save = useMutation({
    mutationFn: () => saveSettingGroup(spec.id, draft),
    onSuccess: result => {
      toast('已保存', 'ok')
      setDraft(result.values)
      setDirty(false)
      queryClient.invalidateQueries({ queryKey: ['settings'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  const reset = useMutation({
    mutationFn: () => resetSettingGroup(spec.id),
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
          hint={<>{SECTION_LABELS[spec.section]} · {spec.hint}</>}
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
                             models={flatSettings}
                             onChange={value => change(field.key, value)} />
              ))}
            </div>
          )}
    </Card>
  )
}

function RenderField({ spec, value, models, onChange }: {
  spec: FieldSpec
  value: unknown
  models?: Record<string, unknown>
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
  const isModelField = spec.key === 'model'
  return (
    <label className="field">
      <span className="field__label">{spec.label}</span>
      <input
        className="input"
        type={spec.type === 'number' ? 'number' : 'text'}
        min={spec.min}
        max={spec.max}
        list={isModelField ? 'settings-models' : undefined}
        value={String(value ?? '')}
        onChange={event => onChange(spec.type === 'number'
          ? Number(event.target.value)
          : event.target.value)}
      />
      {isModelField && <ModelOptions models={models} />}
      {spec.hint && <span className="field__hint">{spec.hint}</span>}
    </label>
  )
}

/** The configured model names, offered as suggestions for a model field. */
function ModelOptions({ models }: { models?: Record<string, unknown> }) {
  const names = typeof models?.model === 'string' && models.model
    ? [models.model as string]
    : []
  return (
    <datalist id="settings-models">
      {[...names].map(name => <option key={name} value={name} />)}
    </datalist>
  )
}
