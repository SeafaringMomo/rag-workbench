import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ExternalLink, PlugZap, RotateCcw, Save } from 'lucide-react'
import {
  fetchStorage, probeStorage, resetStorage, saveStorage,
} from '../api/endpoints'
import type { StorageProbeResult } from '@rag-workbench/ui'
import { useAppStore } from '../store'
import { Badge, Card, Empty } from '@rag-workbench/ui'

/**
 * Milvus / MinIO endpoints, at runtime.
 *
 * The values are persisted to `app_settings`, never back into `.env`, and take
 * effect on the next storage call. Probing creates the bucket / database when
 * they are missing, which is why it is a separate, explicit action.
 */
export default function StoragePage() {
  const queryClient = useQueryClient()
  const toast = useAppStore(state => state.toast)
  const storage = useQuery({ queryKey: ['storage'], queryFn: fetchStorage })
  const [milvusHost, setMilvusHost] = useState('')
  const [milvusPort, setMilvusPort] = useState('')
  const [minioHost, setMinioHost] = useState('')
  const [minioPort, setMinioPort] = useState('')
  const [probe, setProbe] = useState<StorageProbeResult | null>(null)

  useEffect(() => {
    if (!storage.data) return
    setMilvusHost(storage.data.milvus.host)
    setMilvusPort(String(storage.data.milvus.port))
    setMinioHost(storage.data.minio.host)
    setMinioPort(String(storage.data.minio.port))
  }, [storage.data])

  const save = useMutation({
    mutationFn: () => saveStorage({
      milvus_host: milvusHost.trim(),
      milvus_port: Number(milvusPort),
      minio_host: minioHost.trim(),
      minio_port: Number(minioPort),
    }),
    onSuccess: result => {
      toast('存储地址已保存，立即生效', 'ok')
      queryClient.setQueryData(['storage'], result)
      queryClient.invalidateQueries({ queryKey: ['config'] })
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  const test = useMutation({
    mutationFn: probeStorage,
    onSuccess: result => {
      setProbe(result)
      const ok = result.milvus.status === 'connected' && result.minio.status === 'connected'
      toast(ok ? 'Milvus 与 MinIO 均可连接' : '连接检测完成，有服务不可用',
        ok ? 'ok' : 'error')
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  const reset = useMutation({
    mutationFn: resetStorage,
    onSuccess: result => {
      toast('已恢复 .env 中的地址', 'ok')
      queryClient.setQueryData(['storage'], result)
      setProbe(null)
    },
    onError: error => toast((error as Error).message, 'error'),
  })

  if (storage.isLoading) return <Empty>加载中…</Empty>
  if (storage.isError) return <Empty>{(storage.error as Error).message}</Empty>
  const data = storage.data!

  return (
    <>
      <header className="page-head">
        <div>
          <h1>存储设置</h1>
          <p>
            修改后立即生效，保存在本地数据库；<strong>不会改写 .env</strong>。
            bucket 与数据库不存在时会自动创建。
          </p>
        </div>
      </header>

      <div className="grid grid--2">
        <Card title="Milvus" hint={`当前 ${data.milvus.uri} · 数据库 ${data.milvus.database || 'default'}`}>
          <div className="grid grid--2">
            <label className="field">
              <span className="field__label">IP / 主机名</span>
              <input className="input" value={milvusHost}
                     onChange={event => setMilvusHost(event.target.value)} />
            </label>
            <label className="field">
              <span className="field__label">gRPC 端口</span>
              <input className="input" type="number" min={1} max={65535}
                     value={milvusPort}
                     onChange={event => setMilvusPort(event.target.value)} />
            </label>
          </div>
          <p className="field__hint" style={{ marginTop: 10 }}>
            collection <code>{data.milvus.collection || '—'}</code>
          </p>
          {data.milvus.console_url && (
            <a className="row small" href={data.milvus.console_url}
               target="_blank" rel="noopener noreferrer" style={{ marginTop: 8 }}>
              <ExternalLink size={13} /> 打开 Milvus 管理界面（{data.milvus.console_url}）
            </a>
          )}
        </Card>

        <Card title="MinIO" hint={`当前 ${data.minio.endpoint}`}>
          <div className="grid grid--2">
            <label className="field">
              <span className="field__label">IP / 主机名</span>
              <input className="input" value={minioHost}
                     onChange={event => setMinioHost(event.target.value)} />
            </label>
            <label className="field">
              <span className="field__label">S3 API 端口</span>
              <input className="input" type="number" min={1} max={65535}
                     value={minioPort}
                     onChange={event => setMinioPort(event.target.value)} />
            </label>
          </div>
          <p className="field__hint" style={{ marginTop: 10 }}>
            原生 bucket <code>{data.minio.bucket || '—'}</code> ·
            LightRAG bucket <code>{data.minio.lightrag_bucket || '—'}</code>
          </p>
          {data.minio.console_url && (
            <a className="row small" href={data.minio.console_url}
               target="_blank" rel="noopener noreferrer" style={{ marginTop: 8 }}>
              <ExternalLink size={13} /> 打开 MinIO 管理界面（{data.minio.console_url}）
            </a>
          )}
        </Card>
      </div>

      <Card>
        <div className="row row--wrap">
          <button className="btn btn--primary" disabled={save.isPending}
                  onClick={() => save.mutate()}>
            <Save size={14} /> 保存设置
          </button>
          <button className="btn" disabled={test.isPending}
                  onClick={() => test.mutate()}>
            <PlugZap size={14} /> 测试连接
          </button>
          <button className="btn btn--danger" disabled={reset.isPending}
                  onClick={() => {
                    if (window.confirm('清除运行时地址，恢复 .env 中的默认值？')) {
                      reset.mutate()
                    }
                  }}>
            <RotateCcw size={14} /> 恢复 .env 默认
          </button>
        </div>
        <p className="field__hint" style={{ marginTop: 10 }}>
          .env 中的默认值：Milvus <code>{data.env.milvus_uri || '—'}</code> ·
          MinIO <code>{data.env.minio_endpoint || '—'}</code>
        </p>
      </Card>

      <Card title="连接检测结果">
        {!probe ? <Empty>点击「测试连接」检查 Milvus 与 MinIO。</Empty> : (
          <div className="stack">
            <ProbeRow name="Milvus" status={probe.milvus.status}
                      detail={probe.milvus.error
                        || `${probe.milvus.uri ?? ''} · ${probe.milvus.collections?.length ?? 0} 个 collection`} />
            <ProbeRow name="MinIO" status={probe.minio.status}
                      detail={probe.minio.error
                        || `${probe.minio.endpoint ?? ''} · ${probe.minio.buckets?.length ?? 0} 个 bucket`} />
          </div>
        )}
      </Card>
    </>
  )
}

function ProbeRow({ name, status, detail }: {
  name: string
  status: 'connected' | 'error'
  detail: string
}) {
  return (
    <div className="row row--between">
      <span className="row" style={{ gap: 8 }}>
        {status === 'connected'
          ? <Badge tone="ok">已连接</Badge>
          : <Badge tone="danger">不可用</Badge>}
        <strong>{name}</strong>
      </span>
      <span className="small muted">{detail}</span>
    </div>
  )
}
