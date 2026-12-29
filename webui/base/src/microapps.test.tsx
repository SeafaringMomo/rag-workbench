import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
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

/**
 * Answer `/api/services` and `/api/config`.
 *
 * `services` is the row status to report, or `null` for a service that is
 * absent from the list entirely (a possible answer when the control plane has
 * not registered it yet). `config` defaults to the real shape; pass
 * `{ microapps: undefined }` to model a server that omits the key.
 */
function stubFetch({ services = 'running', config = CONFIG }: {
  services?: ServiceStatus | null
  config?: Record<string, unknown>
} = {}) {
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    if (url === '/api/services') {
      return json({
        services: services === null ? [] : (['split', 'ingest'] as const).map(name => ({
          name, label: name, status: services, managed: true, pid: 1,
          url: `http://127.0.0.1:${name === 'split' ? 8101 : 8102}`,
          busy: 0, error: '',
        })),
      })
    }
    return json(config)
  }))
}

type ServiceStatus = 'running' | 'external' | 'stopped'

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
  // Unmount first: `setRuntime(null)` synchronously notifies every mounted host
  // through `useSyncExternalStore`. RTL's auto-cleanup runs *after* this
  // afterEach (vitest runs afterEach hooks in reverse registration order), so
  // without this the notification setStates a still-mounted component outside
  // `act` and every case prints a warning. Unmounting first makes that
  // notification reach no subscriber.
  cleanup()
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
    stubFetch({ services: 'stopped' })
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

  it('does not blank the frame when the service row is missing', async () => {
    // `/api/services` can omit a row (the service was never registered). That is
    // not a healthy status, so it must explain itself instead of a bare iframe.
    stubFetch({ services: null })
    render(
      <QueryClientProvider client={client()}>
        <MemoryRouter initialEntries={['/split']}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    const direct = await screen.findByRole('link', { name: '直接打开' }, { timeout: 10_000 })
    expect(direct).toHaveAttribute('href', 'http://127.0.0.1:8101')
    expect(document.querySelector('micro-app')).toBeNull()
  })

  it('does not blank the frame when the service list fails', async () => {
    // A failed `/api/services` answers no status at all; the notice still has
    // to appear, because the alternative is an unexplained empty frame.
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/services') throw new TypeError('Failed to fetch')
      return json(CONFIG)
    }))
    render(
      <QueryClientProvider client={client()}>
        <MemoryRouter initialEntries={['/ingest']}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    const direct = await screen.findByRole('link', { name: '直接打开' }, { timeout: 10_000 })
    expect(direct).toHaveAttribute('href', 'http://127.0.0.1:8102')
    expect(document.querySelector('micro-app')).toBeNull()
  })

  it('says the address is unconfigured instead of loading forever', async () => {
    // `microapps` is optional in `AppConfig`: a server that omits it would leave
    // the host on "加载中…" for the life of the page without this branch.
    stubFetch({ config: { ...CONFIG, microapps: undefined } })
    render(
      <QueryClientProvider client={client()}>
        <MemoryRouter initialEntries={['/split']}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    expect(await screen.findByText(/子应用地址未配置/, {}, { timeout: 10_000 }))
      .toBeInTheDocument()
    expect(screen.queryByText('加载中…')).not.toBeInTheDocument()
    expect(document.querySelector('micro-app')).toBeNull()
  })

  it('keeps a healthy frame mounted when a later services poll fails', async () => {
    // One transient `/api/services` error must not unmount the child: that would
    // destroy an in-progress upload inside the iframe. Health is latched, so the
    // `<micro-app>` node survives the failure.
    let fail = false
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url === '/api/services') {
        if (fail) throw new TypeError('Failed to fetch')
        return json({
          services: (['split', 'ingest'] as const).map(name => ({
            name, label: name, status: 'running', managed: true, pid: 1,
            url: `http://127.0.0.1:${name === 'split' ? 8101 : 8102}`,
            busy: 0, error: '',
          })),
        })
      }
      return json(CONFIG)
    }))
    render(
      <QueryClientProvider client={client()}>
        <MemoryRouter initialEntries={['/split']}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    await waitFor(() => {
      expect(document.querySelector('micro-app')).not.toBeNull()
    }, { timeout: 10_000 })

    fail = true
    // A poll is what fails now; refetch the query directly to make it happen
    // without waiting on the 3 s interval.
    fireEvent(window, new Event('focus'))
    await waitFor(() => {
      expect(screen.getByText(/暂时无法确认服务状态/)).toBeInTheDocument()
    }, { timeout: 10_000 })
    expect(document.querySelector('micro-app')).not.toBeNull()
    expect(screen.queryByRole('link', { name: '直接打开' })).not.toBeInTheDocument()
  })

  it('renders the frame for a service the control plane does not manage', async () => {
    // `external` is healthy: something answers on the port, just not this
    // process. It must get the real iframe, not the notice.
    stubFetch({ services: 'external' })
    render(
      <QueryClientProvider client={client()}>
        <MemoryRouter initialEntries={['/split']}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    await waitFor(() => {
      expect(document.querySelector('micro-app')).not.toBeNull()
    }, { timeout: 10_000 })
    expect(screen.queryByRole('link', { name: '直接打开' })).not.toBeInTheDocument()
  })
})

describe('the base loads each app from its own address', () => {
  it('renders the split app at /split', async () => {
    stubFetch()
    renderAppAt('/split')

    await waitFor(() => {
      expect(document.querySelector('micro-app')?.getAttribute('name')).toBe('split')
    }, { timeout: 10_000 })
    expect(document.querySelector('micro-app')?.getAttribute('url'))
      .toBe('http://127.0.0.1:8101')
  })

  it('renders the ingest app at /ingest', async () => {
    stubFetch()
    renderAppAt('/ingest')

    await waitFor(() => {
      expect(document.querySelector('micro-app')?.getAttribute('name')).toBe('ingest')
    }, { timeout: 10_000 })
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
    }, { timeout: 10_000 })
    const node = document.querySelector('micro-app')
    expect(setData).toHaveBeenLastCalledWith('split', { theme: 'light', tab: 'split' })

    fireEvent.click(screen.getByText('to-conversions'))

    // Same DOM node: the route change updated the tab prop, not a remount, so
    // the child keeps its in-flight uploads and its state.
    expect(document.querySelector('micro-app')).toBe(node)
    await waitFor(() => {
      expect(setData).toHaveBeenLastCalledWith('split', { theme: 'light', tab: 'conversions' })
    }, { timeout: 10_000 })
  })
})
