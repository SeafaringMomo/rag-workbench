import { act, fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from './App'

/**
 * The split app hosts two tabs: the splitter and the MinerU conversions page.
 *
 * Which one is shown comes from the host: the base shell mounts the same app
 * for `/split` and `/conversions` and passes the active tab as host data. A
 * standalone open (no shell) defaults to the splitter. Both directions matter:
 * the initial payload must be honoured on the first render, and a later
 * `datachange` must switch the tab while the app is mounted.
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

/** Enough of the API for either page to render its heading. */
function stubFetch() {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url.startsWith('/v1/jobs')) {
      return new Response(JSON.stringify({ jobs: [] }),
        { status: 200, headers: { 'Content-Type': 'application/json' } })
    }
    if (url.startsWith('/v1/conversions')) {
      return new Response(JSON.stringify({
        mineru_configured: false, mineru_async: false, mineru_extensions: [], items: [],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }
    if (url.startsWith('/v1/usage/summary')) {
      return new Response(JSON.stringify({
        calls: 0, successes: 0, input_tokens: 0, output_tokens: 0, total_tokens: 0,
        models: [], domains: {}, recent: [],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }
    if (url.startsWith('/v1/settings')) {
      return new Response(JSON.stringify({ group: 'x', values: {} }),
        { status: 200, headers: { 'Content-Type': 'application/json' } })
    }
    // /v1/config
    return new Response(JSON.stringify({
      models: [], upload_max_mb: 100, mineru_configured: false,
      mineru_extensions: [], split_chat_model: 'chat',
    }), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
}

afterEach(() => {
  vi.unstubAllGlobals()
  delete (window as unknown as { microApp?: unknown }).microApp
  delete document.documentElement.dataset.theme
})

describe('split app', () => {
  it('renders the conversions tab when the base app asks for it', () => {
    stubFetch()
    ;(window as any).microApp = { getData: () => ({ tab: 'conversions' }) }

    renderApp()

    expect(screen.getByText('文档转换')).toBeInTheDocument()
  })

  it('defaults to the splitter when no tab was passed', () => {
    stubFetch()

    renderApp()

    expect(screen.getByText('文档切分')).toBeInTheDocument()
    expect(screen.queryByText('文档转换')).not.toBeInTheDocument()
  })

  it('switches when the host pushes a new tab after mount', () => {
    stubFetch()
    let push: ((data: { tab?: string }) => void) | undefined
    ;(window as any).microApp = {
      getData: () => ({ tab: 'split' }),
      addDataListener: (callback: (data: { tab?: string }) => void) => { push = callback },
      removeDataListener: () => {},
    }

    renderApp()
    expect(screen.getByText('文档切分')).toBeInTheDocument()

    act(() => push?.({ tab: 'conversions' }))

    expect(screen.getByText('文档转换')).toBeInTheDocument()
    expect(screen.queryByText('文档切分')).not.toBeInTheDocument()
  })

  it('lets a standalone open switch tabs itself', () => {
    stubFetch()

    renderApp()
    fireEvent.click(screen.getByRole('tab', { name: '转换' }))

    expect(screen.getByText('文档转换')).toBeInTheDocument()
  })

  it('applies the theme the shell pushed to this document', () => {
    stubFetch()
    ;(window as any).microApp = { getData: () => ({ theme: 'dark' }) }

    renderApp()

    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})
