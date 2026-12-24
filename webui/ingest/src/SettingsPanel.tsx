import { useState } from 'react'
import { Drawer, SettingsGroupForm, type GroupSpec, type SettingsApi } from '@rag-workbench/ui'
import {
  fetchSettingGroup, resetSettingGroup, saveSettingGroup,
} from './api/endpoints'

/**
 * The ingest app's settings, in a drawer rather than a page.
 *
 * Two groups belong to this service: the storage names a write resolves to
 * (`ingest`) and this service's own models and engine (`ingest-model`). The
 * split groups live in the other app; the base shell's `/settings` route does
 * not exist here.
 *
 * Ranges and the engine list mirror `rag_ingest/settings.py`: the service
 * refuses an unknown engine, so the select offers exactly the two it knows.
 */
export const INGEST_GROUPS: GroupSpec[] = [
  {
    id: 'ingest',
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
  {
    id: 'ingest-model',
    title: '模型与引擎',
    hint: '嵌入模型决定索引的集合名；引擎决定写入哪套存储。',
    fields: [
      { key: 'chat_model', label: '对话模型', type: 'text',
        hint: '留空则使用 .env 的 CHAT_MODEL。' },
      { key: 'embedding_model', label: '嵌入模型', type: 'text',
        hint: 'LightRAG 用它在集合名里标记维度。' },
      { key: 'engine', label: '引擎', type: 'select', options: [
        { value: 'lightrag', label: 'lightrag（图谱 + 向量）' },
        { value: 'native', label: 'native（原生切片集合）' },
      ] },
    ],
  },
]

const API: SettingsApi = {
  fetch: fetchSettingGroup,
  save: saveSettingGroup,
  reset: resetSettingGroup,
}

/** The drawer. A tab row switches between the two groups this service owns. */
export function SettingsPanel({ initialGroup = 'ingest', onClose }: {
  initialGroup?: string
  onClose: () => void
}) {
  const [active, setActive] = useState(initialGroup)
  const group = INGEST_GROUPS.find(spec => spec.id === active) ?? INGEST_GROUPS[0]

  return (
    <Drawer open title="入库设置"
            hint="修改立即生效，无需重启；恢复默认即删除该组覆盖值。"
            onClose={onClose}>
      <div className="row row--wrap" role="tablist" aria-label="入库设置分组"
           style={{ marginBottom: 14 }}>
        {INGEST_GROUPS.map(spec => (
          <button key={spec.id} role="tab" aria-selected={spec.id === group.id}
                  className={`btn${spec.id === group.id ? ' btn--primary' : ''}`}
                  onClick={() => setActive(spec.id)}>
            {spec.title}
          </button>
        ))}
      </div>
      <SettingsGroupForm key={group.id} spec={group} api={API} />
    </Drawer>
  )
}
