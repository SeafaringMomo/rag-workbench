import { useState } from 'react'
import { Drawer, SettingsGroupForm, type GroupSpec, type SettingsApi } from '@rag-workbench/ui'
import {
  fetchSettingGroup, resetSettingGroup, saveSettingGroup,
} from './api/endpoints'

/**
 * The ingest app's settings, in a drawer rather than a page.
 *
 * Only the model group is presented. One group this service still stores is
 * deliberately *hidden* rather than shown as a control that does nothing:
 *
 * - `ingest` (bucket / Milvus database / workspace / Neo4j names): nothing reads
 *   these as defaults — the ingest page's per-job target inputs are the real
 *   values — so a "入库默认值" tab would look like it changed a write and not.
 *
 * `ingest-model`'s `engine` genuinely selects the storage family now —
 * `strategy_for()` returns `char-chunk` for `native` and `lightrag-graph`
 * otherwise — but it has no control here yet: exposing it is pending UI work,
 * not the "selector would lie" problem the hidden groups had.
 *
 * The backend groups stay in `rag_ingest/settings.py`; this file only stops
 * presenting the lying controls. `embedding_model` stays: it names the collection
 * and `chat.retrieve`'s guard compares against it.
 */
export const INGEST_GROUPS: GroupSpec[] = [
  {
    id: 'ingest-model',
    title: '模型',
    hint: '嵌入模型决定索引的集合名。',
    fields: [
      { key: 'chat_model', label: '对话模型', type: 'text',
        hint: '留空则使用 .env 的 CHAT_MODEL。' },
      { key: 'embedding_model', label: '嵌入模型', type: 'text',
        hint: 'LightRAG 用它在集合名里标记维度，检索前会校验一致。' },
    ],
  },
]

const API: SettingsApi = {
  fetch: fetchSettingGroup,
  save: saveSettingGroup,
  reset: resetSettingGroup,
}

/** The drawer. The tab row lists the group(s) this service presents. */
export function SettingsPanel({ initialGroup = 'ingest-model', onClose }: {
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
