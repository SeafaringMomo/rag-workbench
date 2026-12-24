import { useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Bot, FileArchive, Loader2, Settings2, Sparkles, Upload, X,
} from 'lucide-react'
import {
  createSplitJob, downloadChunks, downloadParse, downloadQa, fetchConfig,
  fetchJobsWithAvailability, fetchSettingGroup, fetchSplitUsage,
} from './api/endpoints'
import type { Chunker } from '@rag-workbench/ui'
import {
  DomainUsageCard, ServiceNotice, useAppStore, useRefreshUsageOnCompletion,
} from '@rag-workbench/ui'
import SplitJobList from './components/SplitJobList'
import ChunkPreview from './components/ChunkPreview'
import { SettingsPanel } from './SettingsPanel'

type Mode = Chunker

/**
 * The split page writes a local chunk set only — no index, no gateway.
 *
 * The two split methods are tabs inside this page; anything that needs more
 * than one field lives behind the gear icons, which open this app's settings
 * drawer on the matching group. The drawer replaced a link to the base shell's
 * settings page: the file picked here must survive a settings change.
 */
export default function SplitPage() {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const config = useQuery({ queryKey: ['config'], queryFn: fetchConfig })
  const jobs = useQuery({
    queryKey: ['jobs', 'split'],
    queryFn: () => fetchJobsWithAvailability('split', 20),
    refetchInterval: 2500,
  })
  // A finish is what changes the numbers, so refresh the cards on that edge.
  useRefreshUsageOnCompletion(jobs.data?.jobs)

  const splitUnavailable = (jobs.data?.unavailable ?? []).includes('split')

  const [mode, setMode] = useState<Mode>('fixed')
  const [file, setFile] = useState<File | null>(null)
  const [chunkSize, setChunkSize] = useState('200')
  const [overlap, setOverlap] = useState('40')
  const [useMineru, setUseMineru] = useState(false)
  // Inline overrides shown once a box is ticked. `null` means "follow the
  // settings panel", which is the server's default for an absent form field.
  const [mineruBackend, setMineruBackend] = useState<string | null>(null)
  const [mineruFallback, setMineruFallback] = useState<boolean | null>(null)
  const [aiModel, setAiModel] = useState<string | null>(null)
  const [aiFallbackFixed, setAiFallbackFixed] = useState<boolean | null>(null)
  const [qaEnabled, setQaEnabled] = useState(false)
  const [qaPairs, setQaPairs] = useState('3')
  const [dragging, setDragging] = useState(false)
  const [activeDocId, setActiveDocId] = useState<string | null>(null)
  // Which settings group the drawer opens on; `null` means closed.
  const [settingsGroup, setSettingsGroup] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)

  const mineruAvailable = config.data?.mineru_configured ?? false
  const aiSettings = useQuery({
    queryKey: ['settings', 'ai-chunking'],
    queryFn: () => fetchSettingGroup('ai-chunking'),
  })
  const mineruSettings = useQuery({
    queryKey: ['settings', 'mineru'],
    queryFn: () => fetchSettingGroup('mineru'),
  })
  const chatModels = (config.data?.models ?? [])
    .filter(model => model.api_style.toLowerCase() === 'chat')
  const extensions = config.data?.mineru_extensions ?? []
  const extension = useMemo(
    () => (file?.name.split('.').pop() || '').toLowerCase(), [file])
  const mineruSupports = useMemo(
    () => Boolean(file) && (extensions.length === 0 || extensions.includes(`.${extension}`)),
    [file, extensions, extension])

  const submit = useMutation({
    mutationFn: () => {
      if (!file) throw new Error('请先选择文件')
      const mineruOn = useMineru && mineruSupports
      return createSplitJob({
        file,
        chunker: mode,
        chunkSize: mode === 'fixed' ? Number(chunkSize) : null,
        chunkOverlap: mode === 'fixed' ? Number(overlap) : null,
        // Only an explicit inline choice is sent; an untouched control must
        // leave the stored setting (and its model) in charge.
        aiOptions: mode === 'ai' && aiModel ? { model: aiModel } : undefined,
        aiFallbackFixed: mode === 'ai' && aiFallbackFixed !== null
          ? aiFallbackFixed : undefined,
        useMineru: mineruOn,
        mineruBackend: mineruOn && mineruBackend ? mineruBackend : undefined,
        mineruFallback: mineruOn && mineruFallback !== null ? mineruFallback : undefined,
        qaPairs: qaEnabled ? Number(qaPairs) : 0,
      })
    },
    onSuccess: result => {
      toast(`已加入切分队列：${result.filename}`, 'ok')
      setActiveDocId(result.document_id)
      setFile(null)
      queryClient.invalidateQueries({ queryKey: ['jobs', 'split'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  function pickFile(next: File | null) {
    if (!next) return
    setFile(next)
    const size = next.size
    // A quick, honest default: ~1.5 characters per token for CJK-heavy text.
    setChunkSize(String(Math.min(800, Math.max(120, Math.round(300 + size / 4096)))))
  }

  return (
    <>
      <header className="page-head">
        <div>
          <h1>文档切分</h1>
          <p>解析并切分文档，结果保存在本地暂存区；入库在「文档入库」页单独进行。</p>
        </div>
      </header>

      <div className="grid grid--2">
        <section className="card">
          <div
            className={`dropzone${dragging ? ' dropzone--over' : ''}`}
            onDragOver={event => {
              event.preventDefault()
              setDragging(true)
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={event => {
              event.preventDefault()
              setDragging(false)
              pickFile(event.dataTransfer.files?.[0] ?? null)
            }}
            onClick={() => inputRef.current?.click()}
            role="button"
            tabIndex={0}
            onKeyDown={event => {
              if (event.key === 'Enter') inputRef.current?.click()
            }}
          >
            <Upload size={22} />
            <span className="dropzone__title">
              {file ? file.name : '拖入文件，或点击选择'}
            </span>
            <span className="dropzone__hint">
              PDF / DOCX / MD / TXT / XLSX / PPTX，单文件上限 {config.data?.upload_max_mb ?? '—'} MB
            </span>
            {file && (
              <button type="button" className="btn btn--ghost btn--icon"
                      onClick={event => {
                        event.stopPropagation()
                        setFile(null)
                      }} title="移除文件">
                <X size={15} />
              </button>
            )}
          </div>
          <input ref={inputRef} type="file" hidden
                 onChange={event => pickFile(event.target.files?.[0] ?? null)} />

          <div className="divider" />

          <div className="row row--between" style={{ marginBottom: 10 }}>
            <div className="row" role="tablist" aria-label="切分方式">
              <button role="tab" aria-selected={mode === 'fixed'}
                      className={`btn ${mode === 'fixed' ? 'btn--primary' : ''}`}
                      onClick={() => setMode('fixed')}>
                <Sparkles size={14} /> 迅速切分
              </button>
              <button role="tab" aria-selected={mode === 'ai'}
                      className={`btn ${mode === 'ai' ? 'btn--primary' : ''}`}
                      onClick={() => setMode('ai')}>
                <Bot size={14} /> AI 辅助切分
              </button>
            </div>
            <button className="btn btn--ghost btn--icon"
                    onClick={() => setSettingsGroup(mode === 'fixed' ? 'chunking' : 'ai-chunking')}
                    title={mode === 'fixed' ? '切分细节设置' : 'AI 切分细节设置'}>
              <Settings2 size={15} />
            </button>
          </div>

          {mode === 'fixed' ? (
            <div className="grid grid--2">
              <label className="field">
                <span className="field__label">目标长度（token）</span>
                <input className="input" type="number" min={128} value={chunkSize}
                       onChange={event => setChunkSize(event.target.value)} />
              </label>
              <label className="field">
                <span className="field__label">重叠（token）</span>
                <input className="input" type="number" min={0} value={overlap}
                       onChange={event => setOverlap(event.target.value)} />
              </label>
              <p className="field__hint" style={{ gridColumn: '1 / -1' }}>
                LightRAG 固定 token 切分；长度与重叠均以 token 计，不是字符。
              </p>
            </div>
          ) : (
            <div className="stack" style={{ gap: 10 }}>
              <p className="field__hint">
                由大模型识别语义断点：模型只返回原文中的短锚点，服务端在原文中定位后切开，
                因此生成内容不会进入索引。窗口大小、单片上限与并发数见
                <button type="button" className="link-button"
                        onClick={() => setSettingsGroup('ai-chunking')}>AI 切分设置</button>。
              </p>
              <label className="field">
                <span className="field__label">切分模型</span>
                <select className="select"
                        value={aiModel ?? String(aiSettings.data?.values.model ?? '')}
                        onChange={event => setAiModel(event.target.value)}>
                  <option value="">
                    跟随设置（{String(aiSettings.data?.values.model ?? '默认对话模型')}）
                  </option>
                  {chatModels.map(model => (
                    <option key={model.name} value={model.name}>{model.name}</option>
                  ))}
                </select>
              </label>
              <label className="checkbox">
                <input type="checkbox"
                       checked={aiFallbackFixed ?? Boolean(aiSettings.data?.values.fallback_fixed)}
                       onChange={event => setAiFallbackFixed(event.target.checked)} />
                <span className="checkbox__body">
                  <span className="checkbox__title">失败时回退为迅速切分</span>
                  <span className="checkbox__hint">
                    模型调用整体失败时改用固定 token 切分，并在 manifest 中记录回退。
                  </span>
                </span>
              </label>
            </div>
          )}

          <div className="divider" />

          <div className="stack">
            <label className="checkbox">
              <input type="checkbox" checked={qaEnabled}
                     onChange={event => setQaEnabled(event.target.checked)} />
              <span className="checkbox__body">
                <span className="checkbox__title">生成问答对</span>
                <span className="checkbox__hint">
                  每个切片最多生成指定数量的问答对，允许少于目标数量。
                </span>
              </span>
            </label>
            {qaEnabled && (
              <div className="row">
                <label className="field" style={{ width: 150 }}>
                  <span className="field__label">每片问答对</span>
                  <input className="input" type="number" min={0} max={20}
                         value={qaPairs}
                         onChange={event => setQaPairs(event.target.value)} />
                </label>
                <button className="btn btn--ghost btn--icon"
                        onClick={() => setSettingsGroup('qa')}
                        title="问答对细节设置">
                  <Settings2 size={15} />
                </button>
                <span className="field__hint">模型与并发在设置中调整。</span>
              </div>
            )}

            <label className="checkbox">
              <input type="checkbox" checked={useMineru && mineruSupports}
                     disabled={!mineruAvailable || !mineruSupports}
                     onChange={event => setUseMineru(event.target.checked)} />
              <span className="checkbox__body">
                <span className="checkbox__title">使用 MinerU 解析</span>
                <span className="checkbox__hint">
                  {mineruAvailable
                    ? (mineruSupports
                      ? '适合扫描件与复杂版式；解析产物可单独下载。'
                      : '当前文件类型不支持 MinerU，将使用本地解析。')
                    : '未配置 MinerU（MINERU_URL），当前仅支持本地解析。'}
                </span>
              </span>
            </label>
            {(useMineru && mineruSupports) && (
              <div className="grid grid--2">
                <label className="field">
                  <span className="field__label">后端</span>
                  <select className="select"
                          value={mineruBackend
                            ?? String(mineruSettings.data?.values.backend ?? '')}
                          onChange={event => setMineruBackend(event.target.value)}>
                    <option value="">跟随设置</option>
                    <option value="pipeline">pipeline</option>
                    <option value="vlm">vlm</option>
                  </select>
                </label>
                <label className="checkbox" style={{ alignSelf: 'end' }}>
                  <input type="checkbox"
                         checked={mineruFallback
                           ?? Boolean(mineruSettings.data?.values.fallback)}
                         onChange={event => setMineruFallback(event.target.checked)} />
                  <span className="checkbox__body">
                    <span className="checkbox__title">失败时回退本地解析</span>
                    <span className="checkbox__hint">
                      MinerU 不可用时改用本地 MarkItDown。
                    </span>
                  </span>
                </label>
              </div>
            )}
            <div className="row">
              {(useMineru && mineruSupports) && (
                <button className="btn" onClick={() => setSettingsGroup('mineru')}>
                  <Settings2 size={14} /> MinerU 高级设置
                </button>
              )}
              {activeDocId && (
                <button className="btn" onClick={() => downloadParse(activeDocId)}
                        title="下载最近一次切分文档的 MinerU 解析产物">
                  <FileArchive size={14} /> 下载解析产物
                </button>
              )}
            </div>
          </div>

          <div className="divider" />

          <div className="row row--between">
            <span className="field__hint">
              {file ? `待处理：${file.name}` : '尚未选择文件'}
            </span>
            <button className="btn btn--primary" disabled={!file || submit.isPending}
                    onClick={() => submit.mutate()}>
              {submit.isPending
                ? <><Loader2 size={15} className="spin" /> 提交中…</>
                : <><Upload size={15} /> 开始切分</>}
            </button>
          </div>
        </section>

        <div className="stack">
          <ServiceNotice unavailable={splitUnavailable ? ['split'] : []}
                         action="最近切分记录可能不完整，切分可以稍后重试" />
          <DomainUsageCard domain="split" load={fetchSplitUsage}
                           hint="AI 锚点调用与问答对生成的消耗，不含入库。" />
          <SplitJobList
            jobs={jobs.data?.jobs ?? []}
            loading={jobs.isLoading}
            activeDocId={activeDocId}
            onSelect={setActiveDocId}
            onDownloadChunks={docId => {
              downloadChunks(docId).catch(error => toast((error as Error).message, 'error'))
            }}
            onDownloadQa={docId => {
              downloadQa(docId).catch(error => toast((error as Error).message, 'error'))
            }}
          />
        </div>
      </div>

      {activeDocId && <ChunkPreview docId={activeDocId} />}

      {settingsGroup && (
        <SettingsPanel initialGroup={settingsGroup}
                       onClose={() => setSettingsGroup(null)} />
      )}
    </>
  )
}
