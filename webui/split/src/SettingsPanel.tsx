import { useState } from 'react'
import { Drawer, SettingsGroupForm, type GroupSpec, type SettingsApi } from '@rag-workbench/ui'
import {
  fetchSettingGroup, resetSettingGroup, saveSettingGroup,
} from './api/endpoints'

/**
 * The split app's settings, in a drawer rather than a page.
 *
 * The base shell's `/settings` route does not exist inside this app, and a gear
 * that navigated away would lose the file the user had already picked. The four
 * groups the splitter reads plus this service's own chat model are shown here;
 * the ingest and storage groups belong to other apps and are not offered.
 *
 * Ranges mirror `rag_split/settings.py`: a value outside them is refused by the
 * service, so showing the bound next to the input is the honest place for it.
 */
export const SPLIT_GROUPS: GroupSpec[] = [
  {
    id: 'chunking',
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
    id: 'split-model',
    title: '切分服务模型',
    hint: 'AI 切分与问答对生成在请求未指定模型时使用它。',
    fields: [
      { key: 'chat_model', label: '默认对话模型', type: 'text',
        hint: '留空则使用 .env 的 CHAT_MODEL。' },
    ],
  },
]

const API: SettingsApi = {
  fetch: fetchSettingGroup,
  save: saveSettingGroup,
  reset: resetSettingGroup,
}

/**
 * The drawer itself. Group switching is a tab row, so every split group is one
 * click apart without leaving the page that owns the picked file.
 *
 * `initialGroup` is where a gear icon lands (`ai-chunking` for the AI tab,
 * `qa` for the question-pair row); the user can move between groups from
 * there.
 */
export function SettingsPanel({ initialGroup = 'chunking', onClose }: {
  initialGroup?: string
  onClose: () => void
}) {
  const [active, setActive] = useState(initialGroup)
  const group = SPLIT_GROUPS.find(spec => spec.id === active) ?? SPLIT_GROUPS[0]

  return (
    <Drawer open title="切分设置"
            hint="修改立即生效，无需重启；恢复默认即删除该组覆盖值。"
            onClose={onClose}>
      <div className="row row--wrap" role="tablist" aria-label="切分设置分组"
           style={{ marginBottom: 14 }}>
        {SPLIT_GROUPS.map(spec => (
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
