import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Download, MessagesSquare, RefreshCw } from 'lucide-react'
import { downloadChunks, downloadQa, fetchChunks, fetchQaPairs, regenerateQa }
  from '../../api/endpoints'
import { useAppStore } from '../../store'
import { Badge, Card, Empty } from '@rag-workbench/ui'

type Tab = 'chunks' | 'qa'

const PAGE = 50

/**
 * Slice preview for one staged document.
 *
 * The manifest line is the provenance record: which chunker ran, in what unit,
 * how many slices, and (for the AI chunker) how many anchors the model
 * hallucinated and were dropped. That is the thing worth checking before an
 * ingest.
 */
export default function ChunkPreview({ docId }: { docId: string }) {
  const [tab, setTab] = useState<Tab>('chunks')
  const [offset, setOffset] = useState(0)
  const toast = useAppStore(state => state.toast)

  const chunks = useQuery({
    queryKey: ['chunks', docId, offset],
    queryFn: () => fetchChunks(docId, offset, PAGE),
  })
  const pairs = useQuery({
    queryKey: ['qa', docId, offset],
    queryFn: () => fetchQaPairs(docId, offset, PAGE),
    enabled: tab === 'qa',
  })

  const manifest = chunks.data?.manifest
  const total = tab === 'chunks' ? chunks.data?.total ?? 0 : pairs.data?.total ?? 0

  return (
    <Card
      title={`切片预览 · ${manifest?.filename ?? docId}`}
      hint={manifest && (
        <span className="row row--wrap small" style={{ gap: 6 }}>
          <Badge tone="accent">{manifest.chunker ?? 'fixed'}</Badge>
          <span>{manifest.chunk_unit === 'token' ? 'token' : '字符'}切分</span>
          <span>· 长度 {manifest.chunk_size ?? '—'}</span>
          <span>· 重叠 {manifest.chunk_overlap ?? 0}</span>
          <span>· 共 {manifest.chunk_count ?? chunks.data?.total ?? 0} 片</span>
          {manifest.parse_engine && <span>· 解析 {manifest.parse_engine}</span>}
          {manifest.llm_calls != null && <span>· 模型调用 {manifest.llm_calls}</span>}
          {Boolean(manifest.dropped_anchors) && (
            <span style={{ color: 'var(--warn)' }}>
              · 丢弃锚点 {manifest.dropped_anchors}
            </span>
          )}
          {manifest.fallback && (
            <Badge tone="warn">回退：{String(manifest.fallback)}</Badge>
          )}
        </span>
      )}
      actions={
        <>
          <div className="row" role="tablist" aria-label="预览内容">
            <button className={`btn${tab === 'chunks' ? ' btn--primary' : ''}`}
                    role="tab" aria-selected={tab === 'chunks'}
                    onClick={() => {
                      setTab('chunks')
                      setOffset(0)
                    }}>
              切片
            </button>
            <button className={`btn${tab === 'qa' ? ' btn--primary' : ''}`}
                    role="tab" aria-selected={tab === 'qa'}
                    onClick={() => {
                      setTab('qa')
                      setOffset(0)
                    }}>
              问答对
            </button>
          </div>
          {tab === 'chunks' ? (
            <button className="btn" onClick={() => downloadChunks(docId)
              .catch(error => toast((error as Error).message, 'error'))}>
              <Download size={14} /> 下载切片包
            </button>
          ) : (
            <>
              <button className="btn" onClick={() => regenerateQa(docId)
                .then(() => toast('已开始重新生成问答对', 'ok'))
                .catch(error => toast((error as Error).message, 'error'))}>
                <RefreshCw size={14} /> 重新生成
              </button>
              <button className="btn" onClick={() => downloadQa(docId)
                .catch(error => toast((error as Error).message, 'error'))}>
                <Download size={14} /> 下载问答对
              </button>
            </>
          )}
        </>
      }
    >
      {tab === 'chunks' ? (
        chunks.isLoading ? <Empty>加载中…</Empty>
          : chunks.isError ? <Empty>{(chunks.error as Error).message}</Empty>
            : chunks.data && chunks.data.chunks.length > 0 ? (
              <div className="chunk-list">
                {chunks.data.chunks.map(chunk => (
                  <article className="chunk" key={chunk.index}>
                    <div className="chunk__head">
                      <span>
                        #{chunk.index + 1}
                        {chunk.page != null && ` · 第 ${chunk.page + 1} 页`}
                        {chunk.section && ` · ${chunk.section}`}
                      </span>
                      <span>{chunk.content.length} 字符</span>
                    </div>
                    <div className="chunk__body">{chunk.content}</div>
                  </article>
                ))}
              </div>
            ) : <Empty>暂无切片。</Empty>
      ) : (
        pairs.isLoading ? <Empty>加载中…</Empty>
          : pairs.isError ? <Empty>{(pairs.error as Error).message}</Empty>
            : pairs.data && pairs.data.pairs.length > 0 ? (
              <div className="chunk-list">
                {pairs.data.pairs.map(pair => (
                  <article className="chunk" key={pair.id}>
                    <div className="chunk__head">
                      <span className="row" style={{ gap: 6 }}>
                        <MessagesSquare size={13} /> 切片 #{pair.chunk_index + 1}
                      </span>
                      <span>{pair.model || '—'}</span>
                    </div>
                    <div className="chunk__body">
                      <strong>Q：</strong>{pair.question}
                      <br />
                      <strong>A：</strong>{pair.answer}
                    </div>
                  </article>
                ))}
              </div>
            ) : <Empty>尚未生成问答对。</Empty>
      )}
      {total > PAGE && (
        <div className="row row--between" style={{ marginTop: 12 }}>
          <button className="btn" disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - PAGE))}>上一页</button>
          <span className="small muted">
            {offset + 1}–{Math.min(offset + PAGE, total)} / {total}
          </span>
          <button className="btn" disabled={offset + PAGE >= total}
                  onClick={() => setOffset(offset + PAGE)}>下一页</button>
        </div>
      )}
    </Card>
  )
}
