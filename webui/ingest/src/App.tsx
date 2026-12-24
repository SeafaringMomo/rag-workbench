/**
 * Placeholder for the ingest micro-app.
 *
 * Task 13 moves the real ingest pages here; until then this only proves the
 * workspace resolves `@rag-workbench/ui` and that the app builds and mounts
 * inside the base shell's iframe.
 */
import { Badge, Card, useHostData } from '@rag-workbench/ui'

export default function App() {
  const { tab } = useHostData()
  return (
    <main style={{ padding: 24 }}>
      <Card title="ingest ready" hint="微前端占位页；真实页面在 Task 13 迁入。">
        <p>
          <Badge tone="ok">ingest</Badge>{' '}
          <span>当前标签：{tab ?? '（未指定）'}</span>
        </p>
      </Card>
    </main>
  )
}
