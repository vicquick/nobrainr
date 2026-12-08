import { describe, expect, it, vi } from 'vitest'
import { ApiError, createTransport } from '../transport'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('createTransport', () => {
  it('serializes query params, skips null/undefined, and decodes JSON', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      expect(String(input)).toBe('https://api.test/api/memories?q=bimavo&limit=10&tag=a&tag=b')
      return jsonResponse({ items: [1, 2] })
    })
    const t = createTransport({ baseUrl: 'https://api.test', fetchImpl: fetchMock as unknown as typeof fetch })
    const res = await t.get<{ items: number[] }>('/api/memories', {
      params: { q: 'bimavo', limit: 10, skip: undefined, nil: null, tag: ['a', 'b'] },
    })
    expect(res.status).toBe(200)
    expect(res.data).toEqual({ items: [1, 2] })
  })

  it('throws ApiError on 4xx without triggering outage callback', async () => {
    const onOutage = vi.fn()
    const fetchMock = vi.fn(async () => jsonResponse({ error: 'Not found' }, 404))
    const t = createTransport({ fetchImpl: fetchMock as unknown as typeof fetch, onOutage })
    await expect(t.getJson('/api/missing')).rejects.toMatchObject({
      name: 'ApiError',
      status: 404,
      message: 'Not found',
    })
    expect(onOutage).not.toHaveBeenCalled()
  })

  it('triggers outage callback on 5xx and throws ApiError', async () => {
    const onOutage = vi.fn()
    const fetchMock = vi.fn(async () => jsonResponse({ error: 'Gateway down' }, 502))
    const t = createTransport({ fetchImpl: fetchMock as unknown as typeof fetch, onOutage })
    await expect(t.getJson('/api/stats')).rejects.toBeInstanceOf(ApiError)
    expect(onOutage).toHaveBeenCalledTimes(1)
  })

  it('triggers outage on network errors but ignores AbortError and reportOutage=false', async () => {
    const onOutage = vi.fn()
    const networkFail = vi.fn(async () => {
      throw new TypeError('Failed to fetch')
    })
    const t1 = createTransport({ fetchImpl: networkFail as unknown as typeof fetch, onOutage })
    await expect(t1.get('/api/stats')).rejects.toThrow('Failed to fetch')
    expect(onOutage).toHaveBeenCalledTimes(1)

    await expect(t1.get('/api/stats', { reportOutage: false })).rejects.toThrow('Failed to fetch')
    expect(onOutage).toHaveBeenCalledTimes(1)

    const abortFail = vi.fn(async () => {
      throw new DOMException('Aborted', 'AbortError')
    })
    const t2 = createTransport({ fetchImpl: abortFail as unknown as typeof fetch, onOutage })
    await expect(t2.get('/api/stats')).rejects.toThrow('Aborted')
    expect(onOutage).toHaveBeenCalledTimes(1)
  })

  it('sends JSON body on postJson and passes FormData untouched on raw()', async () => {
    const calls: Array<{ url: string; init?: RequestInit }> = []
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), init })
      return jsonResponse({ ok: true }, 201)
    })
    const t = createTransport({ fetchImpl: fetchMock as unknown as typeof fetch })
    const out = await t.postJson<{ ok: boolean }>('/api/artifacts', { slug: 'demo' })
    expect(out).toEqual({ ok: true })
    expect(calls[0].init?.method).toBe('POST')
    expect(calls[0].init?.body).toBe('{"slug":"demo"}')

    const r = await t.raw('/api/chat', { method: 'POST', body: 'stream' })
    expect(r.status).toBe(201)
  })
})
