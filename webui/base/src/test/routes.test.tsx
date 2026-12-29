import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from '../App'

/**
 * The base app has no settings page any more.
 *
 * Its per-service groups moved to the child apps as `/v1/settings/{group}`;
 * only the model picker (on the overview) and storage (`/storage`) remain here.
 * `/settings` must therefore fall through the route table to the overview
 * instead of rendering a page that would call a route the control plane no
 * longer registers.
 */

function json(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })
}

const CONFIG = {
  chat_model: 'chat', embedding_model: 'embed', models: [],
  mineru_configured: false, mineru_extensions: [], upload_max_mb: 100,
  version: 't',
}

function stubFetch() {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.startsWith('/api/jobs')) return json([])
    if (url.startsWith('/api/usage')) {
      return json({ calls: 0, successes: 0, input_tokens: 0, output_tokens: 0,
                    total_tokens: 0, models: [], domains: {}, recent: [] })
    }
    if (url.startsWith('/api/health')) return json({ models: [], services: [] })
    if (url === '/api/services') return json({ services: [] })
    return json(CONFIG)
  }))
}

function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('base routes', () => {
  it('sends /settings to the overview instead of a settings page', async () => {
    stubFetch()
    renderAt('/settings')
    expect(await screen.findByRole('heading', { name: '总览' })).toBeInTheDocument()
  })

  it('has no settings entry in the sidebar', async () => {
    stubFetch()
    renderAt('/')
    await screen.findByRole('heading', { name: '总览' })
    // `存储设置` stays; the standalone `设置` entry that led to the deleted
    // group page must not.
    const sidebar = document.querySelector('.sidebar')
    expect(sidebar?.querySelector('a[href="/settings"]')).toBeNull()
    const labels = Array.from(sidebar?.querySelectorAll('.nav-link') ?? [])
      .map(link => link.textContent?.trim())
    expect(labels).not.toContain('设置')
  })
})
