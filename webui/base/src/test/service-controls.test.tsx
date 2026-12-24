import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import OverviewPage from '../pages/OverviewPage'

/**
 * The 服务 card on the Overview page: one row per service with a start/stop
 * button. The button is an operator action, so the page must say which state
 * it is looking at — a service it started, one started elsewhere, or none.
 */

type Row = {
  name: string
  label: string
  status: 'running' | 'external' | 'stopped'
  managed: boolean
  pid: number | null
  url: string
  busy: number
  error: string
}

function json(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  })
}

const USAGE = {
  domain: 'split',
  totals: { calls: 0, total_tokens: 0, input_tokens: 0, output_tokens: 0 },
  calls: 0, successes: 0, input_tokens: 0, output_tokens: 0,
  total_tokens: 0, models: [], domains: {}, recent: [],
}

/** Every background call the Overview page makes, answered plausibly. */
function stub(row: (name: string) => Row) {
  const calls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    calls.push(`${init?.method ?? 'GET'} ${url}`)
    if (url === '/api/services') {
      return json({ services: [row('split'), row('ingest')] })
    }
    if (url.startsWith('/api/services/')) {
      const name = url.split('/')[3]
      return json({ ...row(name), status: 'running', managed: true })
    }
    if (url.startsWith('/api/usage')) return json(USAGE)
    if (url.startsWith('/api/jobs')) return json([])
    if (url === '/api/health') {
      return json({ services: [], models: [], storage: [], checked_at: null })
    }
    if (url === '/api/config') {
      return json({ chat_model: 'c', embedding_model: 'e', models: [],
                    mineru_configured: false, mineru_extensions: [],
                    upload_max_mb: 100, version: 't' })
    }
    if (url === '/api/documents') return json([])
    return json({})
  }))
  return calls
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter><OverviewPage /></MemoryRouter>
    </QueryClientProvider>,
  )
}

const stopped = (name: string): Row => ({
  name, label: name === 'split' ? '切分服务' : '入库服务', status: 'stopped',
  managed: false, pid: null, url: 'http://127.0.0.1:8101', busy: 0, error: '',
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('service controls', () => {
  it('starts a stopped service', async () => {
    const calls = stub(stopped)
    renderPage()

    // The button appears once `/api/services` resolves; when the whole suite
    // shares one jsdom worker that can take longer than the 1 s default.
    fireEvent.click(await screen.findByRole(
      'button', { name: '启动切分服务' }, { timeout: 5000 }))

    await waitFor(() => expect(calls).toContain('POST /api/services/split/start'))
  })

  it('says when a service was started outside the control plane', async () => {
    stub(name => ({ ...stopped(name), status: 'external' }))
    renderPage()

    expect(await screen.findAllByText('运行中（外部启动）')).toHaveLength(2)
    expect(screen.queryByRole('button', { name: '停止切分服务' })).toBeNull()
  })

  it('asks before stopping a service whose jobs would be cancelled', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const calls = stub(name => ({ ...stopped(name), status: 'running',
                                  managed: true, busy: 2 }))
    renderPage()

    fireEvent.click(await screen.findByRole('button', { name: '停止切分服务（取消 2 个任务）' }))

    expect(confirm).toHaveBeenCalled()
    await waitFor(() => expect(calls).toContain('POST /api/services/split/stop?force=true'))
  })
})
