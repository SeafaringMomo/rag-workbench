import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Search, Share2 } from 'lucide-react'
import Graph from 'graphology'
import forceAtlas2 from 'graphology-layout-forceatlas2'
import Sigma from 'sigma'
import { post } from '@rag-workbench/ui'
import { Card, Empty } from '@rag-workbench/ui'
import { fetchGraphWorkspaces } from '../api/endpoints'

interface GraphNode {
  id: string
  label: string
  type: string
  properties: Record<string, unknown>
}

interface GraphEdge {
  id: string
  source: string
  target: string
  description?: string
  weight?: number
}

interface Subgraph {
  nodes: GraphNode[]
  edges: GraphEdge[]
  truncated?: boolean
  label?: string
}

const PALETTE = ['#2563eb', '#7c3aed', '#0d9488', '#db2777', '#ea580c',
  '#0891b2', '#65a30d', '#9333ea']

/**
 * LightRAG's entity graph on a sigma canvas.
 *
 * The server returns a bounded subgraph; the layout is computed once per
 * response with forceAtlas2 and then pinned (`inferSettings` is deliberately
 * not re-run on every render). The canvas is destroyed on unmount, which is the
 * only reliable way to release sigma's WebGL context.
 */
export default function GraphPage() {
  const [label, setLabel] = useState('*')
  const [search, setSearch] = useState('')
  const [depth, setDepth] = useState(2)
  // Which workspace (LightRAG's Neo4j label namespace) to read. `''` means
  // "whatever the deployment uses", which is what the labelled default renders;
  // choosing `lightrag` here is what makes the workbench's own 268 entities
  // visible when the deployment's default namespace is `base`.
  const [workspace, setWorkspace] = useState('')
  const containerRef = useRef<HTMLDivElement>(null)
  const sigmaRef = useRef<Sigma | null>(null)

  // The picker's options. A failed call leaves it empty and `workspace` at `''`,
  // so the page still reads the deployment's own graph rather than breaking.
  const spaces = useQuery({
    queryKey: ['graph', 'workspaces'],
    queryFn: fetchGraphWorkspaces,
    retry: 0,
  })
  const workspaceOptions = useMemo(() => spaces.data?.workspaces ?? [], [spaces.data])
  // Sent on every graph read; an empty string means "the deployment's own".
  const ws = workspace ? `&workspace=${encodeURIComponent(workspace)}` : ''

  const popular = useQuery({
    queryKey: ['graph', 'popular', workspace],
    queryFn: () => post<{ labels: string[] }>(`/api/graph/labels/popular?limit=60${ws}`),
    retry: 0,
  })

  const graph = useQuery({
    queryKey: ['graph', 'subgraph', label, depth, workspace],
    queryFn: () => post<Subgraph>(
      `/api/graph/subgraph?label=${encodeURIComponent(label)}&max_depth=${depth}&max_nodes=400${ws}`),
    retry: 0,
  })

  const typeColors = useMemo(() => {
    const types = new Map<string, string>()
    let index = 0
    for (const node of graph.data?.nodes ?? []) {
      if (!types.has(node.type)) {
        types.set(node.type, PALETTE[index % PALETTE.length])
        index += 1
      }
    }
    return types
  }, [graph.data])

  useEffect(() => {
    const container = containerRef.current
    const data = graph.data
    if (!container || !data || data.nodes.length === 0) return

    const model = new Graph()
    for (const node of data.nodes) {
      model.addNode(node.id, {
        label: node.label || node.id,
        x: Math.random(),
        y: Math.random(),
        size: 4 + Math.min(12, Object.keys(node.properties ?? {}).length),
        color: typeColors.get(node.type) ?? PALETTE[0],
      })
    }
    for (const edge of data.edges) {
      if (model.hasNode(edge.source) && model.hasNode(edge.target)
          && !model.hasEdge(edge.source, edge.target)) {
        model.addEdge(edge.source, edge.target, { size: 1 })
      }
    }
    if (model.order > 1) {
      forceAtlas2.assign(model, {
        iterations: Math.min(300, 40 + model.order * 2),
        settings: { gravity: 1, scalingRatio: 8, slowDown: 2 },
      })
    }

    const renderer = new Sigma(model, container, {
      renderLabels: true,
      labelDensity: 0.4,
      labelGridCellSize: 90,
      labelRenderedSizeThreshold: 6,
    })
    sigmaRef.current = renderer
    return () => {
      renderer.kill()
      sigmaRef.current = null
    }
  }, [graph.data, typeColors])

  return (
    <>
      <header className="page-head">
        <div>
          <h1>知识图谱</h1>
          <p>浏览 LightRAG 已构建的实体与关系。仅入库 Neo4j 的文档才出现在这里。</p>
        </div>
      </header>

      <Card
        title="子图"
        hint={graph.data
          ? `${graph.data.nodes.length} 个实体 · ${graph.data.edges.length} 条关系`
          + (graph.data.truncated ? '（已截断）' : '')
          : "从常用实体进入，或定位一个实体名；「全图」取整张图（受节点上限约束）。"}
      >
        <div className="toolbar">
          <label className="field">
            <span className="field__label">Workspace</span>
            <select className="select" value={workspace}
                    onChange={event => { setWorkspace(event.target.value); setLabel('*') }}>
              {/* A default option first, chosen before `/workspaces` answers, so
                  the page never renders a blank select while it loads. */}
              <option value="">{spaces.data?.default || '默认'}</option>
              {workspaceOptions
                .filter(name => name !== spaces.data?.default)
                .map(name => (
                  <option key={name} value={name}>
                    {name}
                    {spaces.data?.counts?.[name] != null
                      ? `（${spaces.data.counts[name]} 个实体）` : ''}
                  </option>
                ))}
            </select>
          </label>
          <label className="field" style={{ width: 90, flex: '0 0 auto' }}>
            <span className="field__label">深度</span>
            <input className="input" type="number" min={1} max={5} value={depth}
                   onChange={event => setDepth(Number(event.target.value))} />
          </label>
          <form className="field" style={{ margin: 0 }}
                onSubmit={event => {
                  event.preventDefault()
                  if (search.trim()) setLabel(search.trim())
                }}>
            <span className="field__label">实体名称</span>
            <span className="row" style={{ gap: 8 }}>
              <input className="input" style={{ minWidth: 200 }} value={search}
                     placeholder="输入实体名后定位"
                     onChange={event => setSearch(event.target.value)} />
              <button className="btn" type="submit"><Search size={14} /> 定位</button>
            </span>
          </form>
          <span className="toolbar__spacer" />
          <button className="btn" onClick={() => setLabel('*')}>
            <Share2 size={14} /> 全图
          </button>
        </div>
        <div className="row row--wrap" style={{ marginBottom: 10 }}>
          {(popular.data?.labels ?? []).slice(0, 18).map(name => (
            <button key={name}
                    className={`btn${label === name ? ' btn--primary' : ''}`}
                    onClick={() => setLabel(name)}>
              {name}
            </button>
          ))}
        </div>

        {graph.isLoading ? <Empty>加载图谱…</Empty>
          : graph.isError ? (
            <Empty>
              图谱暂不可用：{(graph.error as Error).message}
              <br />
              未入库 Neo4j 时这是正常现象。
            </Empty>
          ) : (graph.data?.nodes.length ?? 0) === 0 ? (
            <Empty>该范围内没有实体。</Empty>
          ) : (
            <div ref={containerRef}
                 style={{ height: '62vh', minHeight: 380, border: '1px solid var(--border)',
                          borderRadius: 'var(--radius-sm)', background: 'var(--bg-subtle)' }} />
          )}

        {typeColors.size > 0 && (
          <div className="row row--wrap" style={{ marginTop: 10 }}>
            {[...typeColors].map(([type, color]) => (
              <span className="row small" key={type} style={{ gap: 5 }}>
                <span style={{ width: 9, height: 9, borderRadius: '50%',
                               background: color, display: 'inline-block' }} />
                {type}
              </span>
            ))}
          </div>
        )}
      </Card>
    </>
  )
}
