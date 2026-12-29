import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { Loader2, Send } from 'lucide-react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import rehypeSanitize from 'rehype-sanitize'
import { post } from '@rag-workbench/ui'
import { Card, Empty } from '@rag-workbench/ui'
/** One retrieved slice. Both engines fill `doc_name` + `content`; the older
 * `file_path` / `source` / `text` spellings are still accepted so a cached
 * response from an older build still renders. */
interface Source {
  doc_name?: string
  content?: string
  doc_id?: string
  chunk_index?: number
  score?: number | null
  chunk_id?: string
  reference_id?: string
  file_path?: string
  source?: string
  text?: string
}

interface Turn {
  role: 'user' | 'assistant'
  content: string
  sources?: Source[]
  model?: string
}

interface ChatResponse {
  answer: string
  model: string
  sources?: Source[]
  entities?: { name?: string; entity?: string; description?: string }[]
}

const MODES = [
  { value: 'mix', label: '综合（图谱 + 向量）' },
  { value: 'local', label: '局部实体' },
  { value: 'global', label: '全局主题' },
  { value: 'hybrid', label: '混合' },
  { value: 'naive', label: '仅向量' },
] as const

/**
 * Ask an indexed store.
 *
 * LightRAG is the only retrieval engine — the workbench chunk store was
 * retired — so this asks the graph index and picks a retrieval mode. Answers
 * render as sanitised Markdown.
 */
export default function ChatPage() {
  const [message, setMessage] = useState('')
  const [mode, setMode] = useState<(typeof MODES)[number]['value']>('mix')
  const [topK, setTopK] = useState(5)
  const [turns, setTurns] = useState<Turn[]>([])

  const ask = useMutation({
    mutationFn: (question: string) => post<ChatResponse>('/api/chat', {
      message: question,
      // `use_rag` is the retired native branch's switch; LightRAG answers from
      // its own index either way, so it stays off.
      use_rag: false,
      engine: 'lightrag',
      lightrag_mode: mode,
      top_k: topK,
      conversation_history: turns.slice(-10).map(turn => ({
        role: turn.role, content: turn.content,
      })),
    }),
    onSuccess: result => {
      setTurns(current => [...current, {
        role: 'assistant', content: result.answer, sources: result.sources,
        model: result.model,
      }])
    },
    onError: error => {
      setTurns(current => [...current, {
        role: 'assistant', content: `请求失败：${(error as Error).message}`,
      }])
    },
  })

  function submit() {
    const question = message.trim()
    if (!question || ask.isPending) return
    setTurns(current => [...current, { role: 'user', content: question }])
    setMessage('')
    ask.mutate(question)
  }

  return (
    <>
      <header className="page-head">
        <div>
          <h1>知识问答</h1>
          <p>向已入库的知识库提问；回答中的模型输出按安全 Markdown 渲染。</p>
        </div>
      </header>

      <Card title="对话" hint="选择引擎与检索参数；清空只影响本次会话的对话记录。">
        <div className="toolbar">
          <label className="field">
            <span className="field__label">检索模式</span>
            <select className="select" value={mode}
                    onChange={event => setMode(event.target.value as typeof mode)}>
              {MODES.map(option => (
                <option key={option.value} value={option.value}>{option.label}</option>
              ))}
            </select>
          </label>
          <label className="field" style={{ width: 90, flex: '0 0 auto' }}>
            <span className="field__label">Top K</span>
            <input className="input" type="number" min={1} max={30} value={topK}
                   onChange={event => setTopK(Number(event.target.value))} />
          </label>
          <span className="toolbar__spacer" />
          <button className="btn" disabled={turns.length === 0}
                  onClick={() => setTurns([])}>清空</button>
        </div>
        {turns.length === 0 ? (
          <Empty>
            还没有提问。请先在 <Link to="/ingest">文档入库</Link> 页建立索引。
          </Empty>
        ) : (
          <div className="stack">
            {turns.map((turn, index) => (
              <article className="chunk" key={index}>
                <div className="chunk__head">
                  <span>{turn.role === 'user' ? '你' : `助手${turn.model ? ` · ${turn.model}` : ''}`}</span>
                </div>
                {turn.role === 'user' ? (
                  <div className="chunk__body">{turn.content}</div>
                ) : (
                  <div className="markdown chunk__body">
                    {/* react-markdown escapes raw HTML itself; rehype-sanitize
                        is the second gate, so model text is never injected. */}
                    <ReactMarkdown remarkPlugins={[remarkGfm]}
                                   rehypePlugins={[rehypeSanitize]}>
                      {turn.content}
                    </ReactMarkdown>
                  </div>
                )}
                {turn.sources && turn.sources.length > 0 && (
                  <details style={{ marginTop: 8 }}>
                    <summary className="small muted">引用来源（{turn.sources.length}）</summary>
                    <ol className="small">
                      {turn.sources.map((source, sourceIndex) => (
                        <li key={sourceIndex} style={{ marginBottom: 6 }}>
                          <span className="muted">
                            {source.doc_name || source.file_path || source.source
                              || source.chunk_id || '—'}
                            {source.chunk_index != null ? ` · 片段 ${source.chunk_index}` : ''}
                            {source.score != null ? ` · ${source.score.toFixed(3)}` : ''}
                          </span>
                          {(source.content || source.text) && (
                            <div>{(source.content || source.text)!.slice(0, 400)}</div>
                          )}
                        </li>
                      ))}
                    </ol>
                  </details>
                )}
              </article>
            ))}
            {ask.isPending && (
              <div className="row muted"><Loader2 size={15} className="spin" /> 思考中…</div>
            )}
          </div>
        )}

        <div className="divider" />
        <div className="row" style={{ alignItems: 'flex-end' }}>
          <textarea className="textarea" style={{ minHeight: 70 }} value={message}
                    placeholder="输入问题，Ctrl+Enter 发送"
                    onChange={event => setMessage(event.target.value)}
                    onKeyDown={event => {
                      if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
                        event.preventDefault()
                        submit()
                      }
                    }} />
          <button className="btn btn--primary" disabled={!message.trim() || ask.isPending}
                  onClick={submit}>
            <Send size={15} /> 发送
          </button>
        </div>
      </Card>
    </>
  )
}
