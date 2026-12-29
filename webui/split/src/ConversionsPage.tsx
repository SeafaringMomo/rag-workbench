import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Download, FileUp, Loader2, RefreshCw, Trash2 } from 'lucide-react'
import {
  deleteConversion, downloadConversion, fetchConversions, retryConversion,
  uploadConversions,
} from './api/endpoints'
import { Badge, Card, Empty, formatTime, useAppStore } from '@rag-workbench/ui'

/**
 * MinerU conversions: upload, follow, download the archives, index a result.
 *
 * This is the split app's second tab. Conversions are `rag-split`'s work — the
 * same service parses and chunks — and the base shell's `/api/conversions`
 * proxy is gone, so the calls below go straight to that service's `/v1`.
 */
export default function ConversionsPage() {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const [files, setFiles] = useState<File[]>([])

  const conversions = useQuery({
    queryKey: ['conversions'],
    queryFn: () => fetchConversions(),
    // The row array lives in `items`; reading it as an array made `.some`
    // throw inside render, which unmounted the whole shell.
    refetchInterval: query => (query.state.data?.items ?? []).some(item =>
      item.status === 'processing' || item.status === 'indexing') ? 2000 : false,
  })

  const upload = useMutation({
    mutationFn: () => uploadConversions(files),
    onSuccess: () => {
      toast('已提交转换', 'ok')
      setFiles([])
      queryClient.invalidateQueries({ queryKey: ['conversions'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  return (
    <>
      <header className="page-head">
        <div>
          <h1>文档转换</h1>
          <p>用 MinerU 把文档转为 Markdown，结果可直接下载或送入切分流程。</p>
        </div>
        <button className="btn" onClick={() => conversions.refetch()}>
          <RefreshCw size={14} /> 刷新
        </button>
      </header>

      <Card title="上传转换"
            hint="支持 MinerU 配置的格式；未配置时使用本地解析。">
        <div className="row" style={{ alignItems: 'flex-end' }}>
          <label className="field" style={{ flex: 1 }}>
            <span className="field__label">选择文件</span>
            <input className="input" type="file" multiple
                   onChange={event => setFiles([...event.target.files ?? []])} />
          </label>
          <button className="btn btn--primary"
                  disabled={files.length === 0 || upload.isPending}
                  onClick={() => upload.mutate()}>
            {upload.isPending
              ? <><Loader2 size={15} className="spin" /> 上传中…</>
              : <><FileUp size={15} /> 开始转换（{files.length}）</>}
          </button>
        </div>
      </Card>

      <Card title="转换记录">
        {conversions.isLoading ? <Empty>加载中…</Empty>
          : conversions.isError ? <Empty>{(conversions.error as Error).message}</Empty>
            : (conversions.data?.items.length ?? 0) === 0 ? <Empty>还没有转换记录。</Empty>
              : (
                <table className="table">
                  <thead>
                    <tr>
                      <th>文件</th>
                      <th>状态</th>
                      <th>字数</th>
                      <th>创建时间</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {conversions.data!.items.map(item => (
                      <tr key={item.id}>
                        <td>
                          {item.filename}
                          {item.error && (
                            <div className="small" style={{ color: 'var(--danger)' }}>
                              {item.error.slice(0, 160)}
                            </div>
                          )}
                        </td>
                        <td><StatusBadge status={item.status} /></td>
                        <td className="num">{item.char_count ?? 0}</td>
                        <td className="small muted">{formatTime(item.created_at)}</td>
                        <td>
                          <div className="row" style={{ gap: 4 }}>
                            {item.status === 'converted' && (
                              <button className="btn btn--ghost btn--icon" title="下载"
                                      onClick={() => downloadConversion(item.id, item.filename)
                                        .catch(error => toast((error as Error).message, 'error'))}>
                                <Download size={15} />
                              </button>
                            )}
                            {item.status === 'failed' && (
                              <button className="btn btn--ghost btn--icon" title="重试"
                                      onClick={() => retryConversion(item.id)
                                        .then(() => queryClient.invalidateQueries({ queryKey: ['conversions'] }))
                                        .catch(error => toast((error as Error).message, 'error'))}>
                                <RefreshCw size={15} />
                              </button>
                            )}
                            <button className="btn btn--ghost btn--icon" title="删除"
                                    onClick={() => {
                                      if (!window.confirm(`删除 ${item.filename}？`)) return
                                      deleteConversion(item.id)
                                        .then(() => queryClient.invalidateQueries({ queryKey: ['conversions'] }))
                                        .catch(error => toast((error as Error).message, 'error'))
                                    }}>
                              <Trash2 size={15} />
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
      </Card>
    </>
  )
}

function StatusBadge({ status }: { status: string }) {
  if (status === 'failed') return <Badge tone="danger">失败</Badge>
  if (status === 'converted') return <Badge tone="ok">已转换</Badge>
  if (status === 'indexed') return <Badge tone="accent">已入库</Badge>
  return <Badge tone="warn">{status}</Badge>
}
