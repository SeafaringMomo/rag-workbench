import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import OverviewPage from '../pages/OverviewPage'

/**
 * The Overview page reads the shell's merged job fan-out.
 *
 * `/api/jobs` stays a plain list; a service that did not answer is named in
 * `X-Unavailable-Services`. The page must say so without hiding the jobs that
 * did arrive. (The two child pages' own notices are pinned in their apps, where
 * the list comes from one service and the notice follows a failed call.)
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

describe('OverviewPage', () => {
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
