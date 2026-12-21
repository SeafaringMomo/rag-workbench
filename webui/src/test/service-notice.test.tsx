import { render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import SplitPage from '../pages/SplitPage'
import IngestPage from '../pages/IngestPage'
import OverviewPage from '../pages/OverviewPage'

/**
 * The three pages that read the service fan-out.
 *
 * `/api/jobs` stays a plain list; a service that did not answer is named in
 * `X-Unavailable-Services`. The page must say so without hiding the jobs that
 * did arrive, and the token cards must refresh when a run finishes — the
 * transition, not the mere presence of a finished job.
 */

type Handler = (url: string, init?: RequestInit) => Response

function stubFetch(handler: Handler) {
  const calls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    calls.push(url)
    return handler(url, init)
  }))
  return calls
}

function json(body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json', ...headers },
  })
}

const CONFIG = {
  chat_model: 'chat', embedding_model: 'embed', models: [],
  mineru_configured: false, mineru_extensions: [], upload_max_mb: 100,
  version: 't',
}

const TARGETS = {
  minio: { available: true, bucket: 'b', bucket_ready: true },
  milvus: { available: true, database: 'd', workspace: '', collection: 'c' },
  neo4j: { available: true, database: 'n', workspace: '' },
}

function job(status: string) {
  return {
    id: 'sp_1', kind: 'split', status, params: {}, result: {},
    message: '', error: null, created_at: '2026-12-21T00:00:00+00:00',
    updated_at: '2026-12-21T00:00:00+00:00',
    items: [{ id: 'i1', job_id: 'sp_1', doc_id: 'd1', filename: 'a.md',
              status, message: '', progress_done: 1,
              progress_total: 1, error: null }],
  }
}

const USAGE = {
  domain: 'split',
  totals: { calls: 1, total_tokens: 5, input_tokens: 3, output_tokens: 2 },
  calls: 1, successes: 1, input_tokens: 3, output_tokens: 2,
  total_tokens: 5, models: [], domains: {}, recent: [],
}

function renderPage(element: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{element}</MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('SplitPage', () => {
  it('shows a non-blocking notice when the split service is unavailable', async () => {
    stubFetch(url => {
      if (url.startsWith('/api/jobs')) {
        return json([], { 'X-Unavailable-Services': 'split' })
      }
      if (url.startsWith('/api/settings/')) return json({ values: {} })
      return json(CONFIG)
    })

    renderPage(<SplitPage />)

    expect(await screen.findByText(/切分服务未连接/)).toBeInTheDocument()
    // The rest of the page still renders: the notice must not replace it.
    expect(screen.getByText('文档切分')).toBeInTheDocument()
  })

  it('refreshes the domain usage when a job reaches a terminal state', async () => {
    let polls = 0
    const calls = stubFetch(url => {
      if (url.startsWith('/api/jobs')) {
        polls += 1
        // First answer is a run in progress; the next poll sees it finish.
        return json([job(polls === 1 ? 'running' : 'completed')])
      }
      if (url.startsWith('/api/usage?domain=split')) return json(USAGE)
      if (url.startsWith('/api/settings/')) return json({ values: {} })
      return json(CONFIG)
    })

    renderPage(<SplitPage />)

    await waitFor(() => {
      const usageCalls = calls.filter(url => url.startsWith('/api/usage?domain=split'))
      expect(usageCalls.length).toBeGreaterThan(1)
    }, { timeout: 8000 })
  })
})

describe('IngestPage', () => {
  it('shows a non-blocking notice when the ingest service is unavailable', async () => {
    stubFetch(url => {
      if (url.startsWith('/api/jobs')) {
        return json([], { 'X-Unavailable-Services': 'ingest' })
      }
      if (url === '/api/ingest/targets') return json(TARGETS)
      if (url === '/api/ingest/documents') return json({ documents: [] })
      return json(CONFIG)
    })

    renderPage(<IngestPage />)

    expect(await screen.findByText(/入库服务未连接/)).toBeInTheDocument()
    expect(screen.getByText('文档入库')).toBeInTheDocument()
  })
})

describe('OverviewPage', () => {
  it('renders a plane that runs in-process without calling it unavailable', async () => {
    stubFetch(url => {
      if (url.startsWith('/api/health')) {
        return json({ models: [], services: [
          { name: '切分服务', status: 'local' },
          { name: '入库服务', status: 'error', error: 'unreachable' },
        ] })
      }
      if (url.startsWith('/api/jobs')) return json([])
      if (url.startsWith('/api/usage')) {
        return json({ calls: 0, successes: 0, input_tokens: 0, output_tokens: 0,
                      total_tokens: 0, models: [], domains: {}, recent: [] })
      }
      return json(CONFIG)
    })

    renderPage(<OverviewPage />)

    // Local is neither "可用" nor "不可用": nothing was probed.
    const row = await screen.findByTitle('本进程内运行')
    expect(row).toHaveTextContent('本进程')
    expect(screen.getByText('不可用')).toBeInTheDocument()  // the one real failure
  })

  it('shows which services are missing from the recent-job list', async () => {
    stubFetch(url => {
      if (url.startsWith('/api/jobs')) {
        return json([], { 'X-Unavailable-Services': 'split,ingest' })
      }
      if (url.startsWith('/api/usage')) {
        return json({ calls: 0, successes: 0, input_tokens: 0, output_tokens: 0,
                      total_tokens: 0, models: [], domains: {}, recent: [] })
      }
      if (url.startsWith('/api/health')) return json({ models: [], services: [] })
      return json(CONFIG)
    })

    renderPage(<OverviewPage />)

    expect(await screen.findByText(/切分服务未连接，入库服务未连接/)).toBeInTheDocument()
  })

  it('breaks the token total into split and ingest rows', async () => {
    stubFetch(url => {
      if (url.startsWith('/api/usage')) {
        return json({
          calls: 3, successes: 3, input_tokens: 10, output_tokens: 5,
          total_tokens: 15, models: [],
          domains: {
            split: { calls: 1, total_tokens: 4, input_tokens: 2, output_tokens: 2 },
            ingest: { calls: 2, total_tokens: 11, input_tokens: 8, output_tokens: 3 },
          },
          recent: [],
        })
      }
      if (url.startsWith('/api/jobs')) return json([])
      if (url.startsWith('/api/health')) return json({ models: [], services: [] })
      return json(CONFIG)
    })

    renderPage(<OverviewPage />)

    // The labels render immediately; the figures arrive with the query, so
    // the assertion waits for the row that carries them.
    expect(await screen.findByText(/^4 tokens · 1 次$/)).toBeInTheDocument()
    expect(screen.getByText(/^11 tokens · 2 次$/)).toBeInTheDocument()
  })
})
