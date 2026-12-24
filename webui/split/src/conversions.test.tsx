import { render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ConversionsPage from './ConversionsPage'

/**
 * The list route answers with `{ mineru_configured, ..., items: [...] }`. The
 * page used to read that body as an array, `data.map` threw inside render, and
 * with no boundary above it the whole app went blank. Rendering the real page
 * is the only way to pin that: a copy of the logic would not have caught it.
 *
 * Moved here with the page: conversions are the split app's second tab now.
 */
function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ConversionsPage />
    </QueryClientProvider>,
  )
}

const ENVELOPE = {
  mineru_configured: true,
  mineru_async: true,
  mineru_extensions: ['.pdf'],
  items: [{
    id: 'c1', batch_id: 'b1', filename: 'sample.md', status: 'indexed',
    char_count: 42, created_at: '2026-12-12T00:00:00+00:00',
    updated_at: '2026-12-12T00:00:00+00:00',
  }],
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('ConversionsPage', () => {
  it('renders the rows from the envelope', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(ENVELOPE), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })))

    renderPage()

    await waitFor(() => expect(screen.getByText('sample.md')).toBeInTheDocument())
    expect(screen.getByText('42')).toBeInTheDocument()
  })

  it('shows the empty state when the envelope has no rows', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(
      JSON.stringify({ ...ENVELOPE, items: [] }),
      { status: 200, headers: { 'Content-Type': 'application/json' } })))

    renderPage()

    await waitFor(() => expect(screen.getByText('还没有转换记录。')).toBeInTheDocument())
  })
})
