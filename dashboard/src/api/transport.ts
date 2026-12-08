/**
 * Unified HTTP transport for the nobrainr dashboard.
 *
 * Replaces the 7-line axios wrapper and the global `window.fetch` monkey-patch
 * with a single deep native-fetch module:
 * - Injectable `fetchImpl` adapter for unit testing without a browser.
 * - Consistent query-string serialization, JSON decoding, and typed `ApiError`.
 * - Direct outage reporting on network failures and 5xx responses (never on
 *   deliberate AbortError cancellations or 4xx client errors).
 * - `raw()` escape hatch for streaming (`ReadableStream`), audio blobs, and
 *   `FormData` uploads — still covered by base URL and outage reporting.
 */

export class ApiError extends Error {
  readonly status: number
  readonly url: string
  readonly body: unknown

  constructor(message: string, status: number, url: string, body?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.url = url
    this.body = body
  }
}

export interface RequestOptions {
  params?: Record<string, unknown>
  headers?: Record<string, string>
  signal?: AbortSignal
  /** Set false to suppress global outage banner reporting for a specific call. */
  reportOutage?: boolean
}

export interface ApiResponse<T> {
  data: T
  status: number
}

export interface TransportConfig {
  baseUrl?: string
  fetchImpl?: typeof fetch
  onOutage?: () => void
}

function buildUrl(baseUrl: string, path: string, params?: Record<string, unknown>): string {
  const full = path.startsWith('http://') || path.startsWith('https://') ? path : `${baseUrl}${path}`
  if (!params) return full
  const qs = new URLSearchParams()
  for (const [key, val] of Object.entries(params)) {
    if (val === undefined || val === null) continue
    if (Array.isArray(val)) {
      for (const item of val) {
        if (item !== undefined && item !== null) qs.append(key, String(item))
      }
    } else {
      qs.set(key, String(val))
    }
  }
  const encoded = qs.toString()
  if (!encoded) return full
  return full.includes('?') ? `${full}&${encoded}` : `${full}?${encoded}`
}

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === 'AbortError') ||
    (err instanceof Error && err.name === 'AbortError')
  )
}

export function createTransport(config: TransportConfig = {}) {
  const baseUrl = config.baseUrl ?? ''
  const fetchFn: typeof fetch =
    config.fetchImpl ?? ((input, init) => globalThis.fetch(input, init))
  let outageReporter: (() => void) | null = config.onOutage ?? null

  function setOutageReporter(fn: (() => void) | null) {
    outageReporter = fn
  }

  function notifyOutage(enabled: boolean) {
    if (enabled && outageReporter) {
      outageReporter()
    }
  }

  async function raw(
    path: string,
    init: RequestInit = {},
    opts: RequestOptions = {}
  ): Promise<Response> {
    const url = buildUrl(baseUrl, path, opts.params)
    const report = opts.reportOutage !== false
    const mergedInit: RequestInit = {
      ...init,
      headers: opts.headers ? { ...opts.headers, ...(init.headers as Record<string, string> | undefined) } : init.headers,
      signal: opts.signal ?? init.signal,
    }
    let res: Response
    try {
      res = await fetchFn(url, mergedInit)
    } catch (err) {
      if (!isAbortError(err)) {
        notifyOutage(report)
      }
      throw err
    }
    if (res.status >= 500) {
      notifyOutage(report)
    }
    return res
  }

  async function requestJson<T>(
    method: string,
    path: string,
    body?: unknown,
    opts: RequestOptions = {}
  ): Promise<ApiResponse<T>> {
    const url = buildUrl(baseUrl, path, opts.params)
    const headers: Record<string, string> = { ...(opts.headers || {}) }
    const init: RequestInit = { method, headers }
    if (body !== undefined) {
      if (body instanceof FormData || typeof body === 'string') {
        init.body = body
      } else {
        headers['Content-Type'] = headers['Content-Type'] || 'application/json'
        init.body = JSON.stringify(body)
      }
    }
    const res = await raw(path, init, { ...opts, params: opts.params })
    let parsed: unknown = undefined
    const ct = res.headers?.get?.('content-type') || ''
    if (res.status !== 204) {
      if (ct.includes('application/json') || ct === '') {
        const text = await res.text()
        if (text) {
          try {
            parsed = JSON.parse(text)
          } catch {
            parsed = text
          }
        }
      } else {
        parsed = await res.text()
      }
    }
    if (!res.ok) {
      const msg =
        typeof parsed === 'object' && parsed !== null && 'error' in parsed && typeof (parsed as { error?: unknown }).error === 'string'
          ? (parsed as { error: string }).error
          : `HTTP ${res.status}`
      throw new ApiError(msg, res.status, url, parsed)
    }
    return { data: parsed as T, status: res.status }
  }

  return {
    setOutageReporter,
    raw,
    get: <T = any>(path: string, opts?: RequestOptions) => requestJson<T>('GET', path, undefined, opts),
    post: <T = any>(path: string, body?: unknown, opts?: RequestOptions) =>
      requestJson<T>('POST', path, body, opts),
    put: <T = any>(path: string, body?: unknown, opts?: RequestOptions) =>
      requestJson<T>('PUT', path, body, opts),
    patch: <T = any>(path: string, body?: unknown, opts?: RequestOptions) =>
      requestJson<T>('PATCH', path, body, opts),
    delete: <T = any>(path: string, opts?: RequestOptions) =>
      requestJson<T>('DELETE', path, undefined, opts),
    getJson: async <T = any>(path: string, opts?: RequestOptions): Promise<T> =>
      (await requestJson<T>('GET', path, undefined, opts)).data,
    postJson: async <T = any>(path: string, body?: unknown, opts?: RequestOptions): Promise<T> =>
      (await requestJson<T>('POST', path, body, opts)).data,
  }
}

export const api = createTransport({
  baseUrl: import.meta.env.VITE_API_BASE || '',
})

export function setOutageReporter(fn: (() => void) | null) {
  api.setOutageReporter(fn)
}

export default api
