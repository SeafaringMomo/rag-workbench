import { Card, Empty } from '@rag-workbench/ui'

export type MicroAppName = 'split' | 'ingest' | 'conversions'

const LABELS: Record<MicroAppName, string> = {
  split: '文档切分',
  ingest: '文档入库',
  // `/conversions` shares the split app, which shows it as a second tab.
  conversions: '文档转换',
}

/**
 * Where a child app's route used to render.
 *
 * The splitter, the ingest page and the conversions page live in the `split`
 * and `ingest` apps now, loaded by the base shell as micro-apps (Task 15
 * replaces this placeholder with the host). Keeping a route here rather than
 * redirecting means the sidebar entry a user clicks explains itself instead of
 * bouncing silently to the overview.
 */
export function MicroAppPlaceholder({ name }: { name: MicroAppName }) {
  return (
    <Card title={LABELS[name]}
          hint="该页面已拆分为独立应用，将由本页的微前端挂载点加载。">
      <Empty>
        微前端接入尚未完成（Task 15）。此后台应用不再包含「{LABELS[name]}」页面。
      </Empty>
    </Card>
  )
}
