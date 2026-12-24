import { render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from './App'

/**
 * The ingest app is one page: three store switches over the staged documents.
 *
 * It talks to `rag-ingest` directly now, so the paths this test stubs are the
 * service's `/v1` surface — the control plane's `/api/ingest/*` proxies are
 * gone, and a page still calling them would fall through to the default answer
 * here and render the wrong thing.
 */
function renderApp() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function json(body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json', ...headers },
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
  delete (window as unknown as { microApp?: unknown }).microApp
  delete document.documentElement.dataset.theme
})

describe('ingest app', () => {
  it('renders the ingest page and its staged-document pick list', async () => {
    const paths: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      paths.push(url)
      if (url.startsWith('/v1/targets')) {
        return json({
          minio: { available: true, bucket: 'b', bucket_ready: true },
          milvus: { available: true, database: 'd', workspace: '', collection: 'c' },
          neo4j: { available: true, database: 'n', workspace: '' },
          profiles: {},
        })
      }
      if (url.startsWith('/v1/documents')) {
        return json({
          documents: [{
            id: 'd1', name: '报告.md', chunks: 12, created_at: '2026-12-21T00:00:00+00:00',
            staged: true,
          }],
          total: 1,
        })
      }
      if (url.startsWith('/v1/jobs')) return json({ jobs: [] })
      if (url.startsWith('/v1/usage/summary')) {
        return json({ calls: 0, successes: 0, input_tokens: 0, output_tokens: 0,
                      total_tokens: 0, models: [], domains: {}, recent: [] })
      }
      return json({ group: 'x', values: {} })
    }))

    renderApp()

    expect(screen.getByText('文档入库')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByText('报告.md')).toBeInTheDocument(),
                  { timeout: 10_000 })
    // The pick list came from the service, not from a control-plane proxy.
    expect(paths.some(path => path.startsWith('/v1/documents'))).toBe(true)
    expect(paths.some(path => path.startsWith('/api/'))).toBe(false)
  })

  it('says so when the ingest service itself cannot be reached', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.startsWith('/v1/jobs')) {
        // A network-level failure: `ApiError(0)` from the client's catch.
        throw new TypeError('Failed to fetch')
      }
      if (url.startsWith('/v1/targets')) {
        return json({
          minio: { available: true }, milvus: { available: true }, neo4j: { available: true },
          profiles: {},
        })
      }
      if (url.startsWith('/v1/documents')) return json({ documents: [], total: 0 })
      return json({ calls: 0, successes: 0, input_tokens: 0, output_tokens: 0,
                    total_tokens: 0, models: [], domains: {}, recent: [] })
    }))

    renderApp()

    expect(await screen.findByText(/入库服务未连接/, {}, { timeout: 10_000 })).toBeInTheDocument()
  })

  it('applies the theme the shell pushed to this document', () => {
    vi.stubGlobal('fetch', vi.fn(async () => json({ documents: [], total: 0 })))
    ;(window as any).microApp = { getData: () => ({ theme: 'dark' }) }

    renderApp()

    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})
