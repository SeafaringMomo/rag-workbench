import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useNavigate } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useAppStore } from '@rag-workbench/ui'
import App from './App'
import { MicroAppHost, setRuntime } from './microapps'

/**
 * The base shell mounts the two child apps as `<micro-app>` iframes.
 *
 * `@micro-zoe/micro-app` cannot be imported here: its module body builds a
 * `Worker` proxy and jsdom has no real `Worker`, so a static import throws
 * `TypeError: Cannot create proxy with a non-object as target` at collection
 * time. The seam in `microapps.tsx` is what makes this file possible — the
 * component renders a plain unknown element and talks to a `setRuntime()`d
 * fake, while the real package is only reached by the dynamic import in
 * `bootMicroApp()`, which no test calls.
 */
function json(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })
}

const CONFIG = {
  chat_model: 'chat',
  embedding_model: 'embed',
  models: [],
  version: 't',
  microapps: { split: 'http://127.0.0.1:8101', ingest: 'http://127.0.0.1:8102' },
}

function stubFetch(status: 'running' | 'stopped' = 'running') {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url === '/api/services') {
      return json({
        services: (['split', 'ingest'] as const).map(name => ({
          name, label: name, status, managed: true, pid: 1,
          url: `http://127.0.0.1:${name === 'split' ? 8101 : 8102}`,
          busy: 0, error: '',
        })),
      })
    }
    return json(CONFIG)
  }))
}

function renderHost(name: 'split' | 'ingest', tab?: string) {
  const port = name === 'split' ? 8101 : 8102
  return render(<MicroAppHost name={name} url={`http://127.0.0.1:${port}`} tab={tab} />)
}

function client() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  })
}

/** Navigation needs to sit inside the router but outside `Routes`. */
function Nav() {
  const navigate = useNavigate()
  return <button onClick={() => navigate('/conversions')}>to-conversions</button>
}

function renderAppAt(path: string) {
  return render(
    <QueryClientProvider client={client()}>
      <MemoryRouter initialEntries={[path]}>
        <Nav />
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  useAppStore.setState({ theme: 'light' })
})

afterEach(() => {
  setRuntime(null)
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('MicroAppHost', () => {
  it('mounts the split micro app with its url and iframe sandbox', () => {
    stubFetch()
    renderHost('split', 'conversions')

    const el = document.querySelector('micro-app')!
    expect(el).not.toBeNull()
    expect(el.getAttribute('name')).toBe('split')
    expect(el.getAttribute('url')).toBe('http://127.0.0.1:8101')
    expect(el.getAttribute('iframe')).not.toBeNull()
    expect(el.getAttribute('router-mode')).toBe('pure')
  })

  it('never imports the micro-app runtime itself', async () => {
    // The point of the seam: reaching this assertion means the module — and so
    // this file — was loaded without the static `@micro-zoe/micro-app` import
    // that would have thrown at collection. The fake is the only runtime here.
    const loaded = await import('./microapps')
    expect(Object.keys(loaded)).toEqual(expect.arrayContaining(['MicroAppHost', 'setRuntime']))
    expect(typeof loaded.bootMicroApp).toBe('function')
  })

  it('sends the tab and the current theme through the injected runtime', () => {
    const setData = vi.fn()
    setRuntime({ setData })
    stubFetch()

    renderHost('split', 'conversions')

    expect(setData).toHaveBeenCalledWith('split', { theme: 'light', tab: 'conversions' })
  })

  it('re-sends when the shell theme changes', () => {
    const setData = vi.fn()
    setRuntime({ setData })
    stubFetch()

    renderHost('ingest')

    act(() => { useAppStore.setState({ theme: 'dark' }) })

    expect(setData).toHaveBeenLastCalledWith('ingest', { theme: 'dark', tab: undefined })
  })

  it('waits for a runtime that arrives after mount', () => {
    stubFetch()
    renderHost('ingest', 'split')
    expect(document.querySelector('micro-app')).not.toBeNull()

    const setData = vi.fn()
    act(() => setRuntime({ setData }))

    expect(setData).toHaveBeenCalledWith('ingest', { theme: 'light', tab: 'split' })
  })

  it('explains a stopped service instead of a blank iframe', async () => {
    stubFetch('stopped')
    render(
      <QueryClientProvider client={client()}>
        <MemoryRouter initialEntries={['/ingest']}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    // Two chained fetches (config, then services) before the notice renders, so
    // this waits longer than `findBy`'s 1 s default under a parallel full run.
    const direct = await screen.findByRole('link', { name: '直接打开' }, { timeout: 10_000 })
    expect(direct).toHaveAttribute('href', 'http://127.0.0.1:8102')
    expect(document.querySelector('micro-app')).toBeNull()
  })
})

describe('the base loads each app from its own address', () => {
  it('renders the split app at /split', async () => {
    stubFetch()
    renderAppAt('/split')

    await waitFor(() => {
      expect(document.querySelector('micro-app')?.getAttribute('name')).toBe('split')
    })
    expect(document.querySelector('micro-app')?.getAttribute('url'))
      .toBe('http://127.0.0.1:8101')
  })

  it('renders the ingest app at /ingest', async () => {
    stubFetch()
    renderAppAt('/ingest')

    await waitFor(() => {
      expect(document.querySelector('micro-app')?.getAttribute('name')).toBe('ingest')
    })
    expect(document.querySelector('micro-app')?.getAttribute('url'))
      .toBe('http://127.0.0.1:8102')
  })

  it('keeps the same split node when going from /split to /conversions', async () => {
    const setData = vi.fn()
    setRuntime({ setData })
    stubFetch()
    renderAppAt('/split')

    await waitFor(() => {
      expect(document.querySelector('micro-app')?.getAttribute('name')).toBe('split')
    })
    const node = document.querySelector('micro-app')
    expect(setData).toHaveBeenLastCalledWith('split', { theme: 'light', tab: 'split' })

    fireEvent.click(screen.getByText('to-conversions'))

    // Same DOM node: the route change updated the tab prop, not a remount, so
    // the child keeps its in-flight uploads and its state.
    expect(document.querySelector('micro-app')).toBe(node)
    await waitFor(() => {
      expect(setData).toHaveBeenLastCalledWith('split', { theme: 'light', tab: 'conversions' })
    })
  })
})
