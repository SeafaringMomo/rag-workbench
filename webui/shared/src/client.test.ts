import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  ApiError, del, download, filenameFrom, get, getWithHeaders, post, postForm,
} from './client'

/** The client is the one place error handling happens, so it is pinned here. */

function mockFetch(response: Partial<Response> & { json?: () => Promise<unknown> }) {
  const fn = vi.fn().mockResolvedValue({
    ok: true,
    status: 200,
    text: () => Promise.resolve(JSON.stringify({ ok: true })),
    headers: new Headers(),
    ...response,
  })
  vi.stubGlobal('fetch', fn)
  return fn
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
  delete (window as any).__API_BASE__
})

describe('api base', () => {
  it('prefixes every request with the injected API base', async () => {
    const calls: string[] = []
    vi.stubGlobal('fetch', (url: string) => {
      calls.push(url)
      return Promise.resolve(new Response('{}'))
    })
    ;(window as any).__API_BASE__ = 'http://127.0.0.1:8101'
    await get('/v1/jobs')
    expect(calls[0]).toBe('http://127.0.0.1:8101/v1/jobs')
  })

  it('uses the same base for downloads', async () => {
    const calls: string[] = []
    vi.stubGlobal('fetch', (url: string) => {
      calls.push(url)
      return Promise.resolve(new Response('zip'))
    })
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', {
      ...URL, createObjectURL: vi.fn().mockReturnValue('blob:x'), revokeObjectURL,
    })
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    ;(window as any).__API_BASE__ = 'http://127.0.0.1:8102'
    // `download()` revokes the object URL on a 1 s timer. Run it under fake
    // timers and drain that timer here: left on real timers it fires after
    // `afterEach` unstubbed `URL`, so `revokeObjectURL` is gone and the run
    // reports an unhandled TypeError (an intermittent red `npm test`).
    vi.useFakeTimers()

    await download('/v1/conversions/a.zip', 'a.zip')

    expect(calls[0]).toBe('http://127.0.0.1:8102/v1/conversions/a.zip')
    vi.advanceTimersByTime(1500)
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:x')
    vi.useRealTimers()
  })

  it('sends no prefix when no base was injected', async () => {
    const calls: string[] = []
    vi.stubGlobal('fetch', (url: string) => {
      calls.push(url)
      return Promise.resolve(new Response('{}'))
    })

    await get('/api/config')

    expect(calls[0]).toBe('/api/config')
  })
})

describe('request', () => {
  it('parses a JSON body', async () => {
    mockFetch({})

    await expect(get('/api/x')).resolves.toEqual({ ok: true })
  })

  it('returns the body and the headers together', async () => {
    // `/api/jobs` names a service that did not answer in a header while its
    // body stays a list, so this boundary has to hand both back.
    mockFetch({
      headers: new Headers({ 'X-Unavailable-Services': 'split' }),
    })

    const { body, headers } = await getWithHeaders<{ ok: boolean }>('/api/x')

    expect(body).toEqual({ ok: true })
    expect(headers.get('X-Unavailable-Services')).toBe('split')
  })

  it('sends a JSON content type for an object body', async () => {
    const fetch = mockFetch({})

    await post('/api/x', { a: 1 })

    const [, init] = fetch.mock.calls[0]
    expect(init.method).toBe('POST')
    expect((init.headers as Record<string, string>)['Content-Type'])
      .toBe('application/json')
    expect(init.body).toBe('{"a":1}')
  })

  it('does not set a content type for FormData', async () => {
    const fetch = mockFetch({})
    const form = new FormData()

    await postForm('/api/x', form)

    const [, init] = fetch.mock.calls[0]
    expect((init.headers as Record<string, string>)['Content-Type']).toBeUndefined()
    expect(init.body).toBe(form)
  })

  it('surfaces a string detail as the error message', async () => {
    mockFetch({
      ok: false,
      status: 422,
      text: () => Promise.resolve(JSON.stringify({ detail: '至少选择一个写入目标' })),
    })

    await expect(get('/api/x')).rejects.toMatchObject({
      name: 'ApiError',
      status: 422,
      detail: '至少选择一个写入目标',
    })
  })

  it('flattens FastAPI validation errors', async () => {
    mockFetch({
      ok: false,
      status: 422,
      text: () => Promise.resolve(JSON.stringify({
        detail: [{ msg: 'field required' }, { msg: 'bad value' }],
      })),
    })

    await expect(get('/api/x')).rejects.toMatchObject({ detail: 'field required；bad value' })
  })

  it('reports a connection failure as a zero-status ApiError', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('ECONNREFUSED')))

    const error = await get('/api/x').catch((caught: unknown) => caught)
    expect(error).toBeInstanceOf(ApiError)
    expect((error as ApiError).status).toBe(0)
    expect((error as ApiError).message).toContain('无法连接服务')
  })

  it('returns undefined for an empty body', async () => {
    mockFetch({ status: 204, text: () => Promise.resolve('') })

    await expect(del('/api/x')).resolves.toBeUndefined()
  })
})

describe('filenameFrom', () => {
  it('prefers the RFC 5987 extended filename', () => {
    expect(filenameFrom(
      "attachment; filename=\"fallback.zip\"; filename*=UTF-8''%E4%B8%AD%E6%96%87.zip",
      'x.zip')).toBe('中文.zip')
  })

  it('falls back to the plain filename', () => {
    expect(filenameFrom('attachment; filename="a-chunks.zip"', 'x.zip'))
      .toBe('a-chunks.zip')
  })

  it('uses the fallback when there is no header', () => {
    expect(filenameFrom(null, 'x.zip')).toBe('x.zip')
  })
})

describe('download', () => {
  it('clicks a link with the server filename and revokes the URL', async () => {
    const blob = new Blob(['zip'])
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      blob: () => Promise.resolve(blob),
      headers: new Headers({ 'Content-Disposition': 'attachment; filename="a.zip"' }),
    }))
    const createObjectURL = vi.fn().mockReturnValue('blob:x')
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    vi.useFakeTimers()

    await download('/api/x', 'fallback.zip')

    expect(click).toHaveBeenCalledOnce()
    vi.advanceTimersByTime(1500)
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:x')
    vi.useRealTimers()
  })

  it('throws instead of saving an error page', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false,
      status: 404,
      text: () => Promise.resolve(JSON.stringify({ detail: 'Document has no staged chunk set' })),
      headers: new Headers(),
    }))

    await expect(download('/api/x', 'x.zip')).rejects.toMatchObject({
      status: 404, detail: 'Document has no staged chunk set',
    })
  })
})
