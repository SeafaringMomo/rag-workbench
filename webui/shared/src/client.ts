/**
 * The single fetch boundary for the UI.
 *
 * Every call resolves to a parsed body or throws `ApiError`, so components
 * never branch on `response.ok` or `response.json()` themselves. Downloads go
 * through `download()` because a binary response must not be parsed as JSON.
 *
 * `window.__API_BASE__` lets a service inject its own origin when this app is
 * loaded as a micro-app inside the base shell: the child is served from
 * `http://127.0.0.1:8101`, so a relative `/v1/jobs` would reach the wrong host.
 */

export class ApiError extends Error {
  status: number
  detail: string

  constructor(status: number, detail: string) {
    super(detail)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

declare global {
  interface Window {
    __API_BASE__?: string
  }
}

/** Read the base on every call: the host injects it before the app starts. */
function apiBase(): string {
  return (window as any).__API_BASE__ ?? ''
}

function detailFrom(payload: unknown, fallback: string): string {
  if (typeof payload === 'string' && payload.trim()) return payload
  if (payload && typeof payload === 'object') {
    const detail = (payload as { detail?: unknown }).detail
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) {
      // FastAPI validation errors: [{loc, msg, ...}]
      return detail
        .map(item => (item && typeof item === 'object' && 'msg' in item
          ? String((item as { msg: unknown }).msg)
          : String(item)))
        .join('；')
    }
  }
  return fallback
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  return (await requestWithHeaders<T>(path, init)).body
}

export interface BodyAndHeaders<T> {
  body: T
  headers: Headers
}

/**
 * A body plus the response headers, for the one endpoint whose answer is
 * partly a header: `/api/jobs` stays a plain list and names a service that did
 * not answer in `X-Unavailable-Services`, so the page can say so without the
 * body shape changing.
 */
async function requestWithHeaders<T>(path: string, init: RequestInit = {}): Promise<BodyAndHeaders<T>> {
  let response: Response
  try {
    response = await fetch(apiBase() + path, {
      ...init,
      headers: {
        ...(init.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
        ...(init.headers || {}),
      },
    })
  } catch (error) {
    throw new ApiError(0, `无法连接服务：${(error as Error).message}`)
  }
  if (!response.ok) {
    let payload: unknown = null
    const text = await response.text()
    if (text) {
      try {
        payload = JSON.parse(text)
      } catch {
        payload = text
      }
    }
    throw new ApiError(response.status, detailFrom(payload, `请求失败（${response.status}）`))
  }
  const headers = response.headers
  if (response.status === 204) return { body: undefined as T, headers }
  const text = await response.text()
  if (!text) return { body: undefined as T, headers }
  return { body: JSON.parse(text) as T, headers }
}

export function get<T>(path: string): Promise<T> {
  return request<T>(path)
}

export function getWithHeaders<T>(path: string): Promise<BodyAndHeaders<T>> {
  return requestWithHeaders<T>(path)
}

export function post<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

export function put<T>(path: string, body?: unknown): Promise<T> {
  return request<T>(path, {
    method: 'PUT',
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

export function del<T>(path: string): Promise<T> {
  return request<T>(path, { method: 'DELETE' })
}

export function postForm<T>(path: string, form: FormData): Promise<T> {
  return request<T>(path, { method: 'POST', body: form })
}

/** Fetch a binary response and save it under the server's suggested name. */
export async function download(path: string, fallbackName: string): Promise<void> {
  const response = await fetch(apiBase() + path)
  if (!response.ok) {
    const text = await response.text()
    let payload: unknown = text
    try {
      payload = JSON.parse(text)
    } catch {
      /* keep the raw text */
    }
    throw new ApiError(response.status, detailFrom(payload, `下载失败（${response.status}）`))
  }
  const blob = await response.blob()
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filenameFrom(response.headers.get('Content-Disposition'), fallbackName)
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  // Revoking immediately can cancel the download in some browsers.
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function filenameFrom(header: string | null, fallback: string): string {
  if (!header) return fallback
  // RFC 5987 first: filename*=UTF-8''... carries the real name.
  const extended = /filename\*=UTF-8''([^;]+)/i.exec(header)
  if (extended) {
    try {
      return decodeURIComponent(extended[1])
    } catch {
      return fallback
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header)
  return plain ? plain[1] : fallback
}
