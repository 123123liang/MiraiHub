import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, setHeaderProvider } from '@/api/http'
import { resetUnauthorizedState, setUnauthorizedHandler } from '@/api/auth'
import { inflightCount, observeXingchiInflight, parseInflightSnapshot, type InflightEvent } from '@/api/xingchi-inflight'
import { toAccountRows, type AccountItem } from '@/api/accounts'

function response(chunks: Uint8Array[], status = 200) {
  const read = vi.fn(async () => chunks.length ? { done: false, value: chunks.shift() } : { done: true })
  const releaseLock = vi.fn()
  return { response: { ok: status === 200, status, headers: new Headers({ 'content-type': 'text/event-stream' }),
    text: async () => '{}', body: { getReader: () => ({ read, releaseLock }) } } as unknown as Response, read, releaseLock }
}
beforeEach(() => { resetUnauthorizedState(); setHeaderProvider(() => ({ 'X-Platform': 'xingchi' })) })
afterEach(() => { vi.unstubAllGlobals(); setHeaderProvider(null); setUnauthorizedHandler(null) })

describe('在途快照与实际集中 stream', () => {
  it.each([null, [], {}, { revision: '1', counts: {} }, { revision: -1, counts: {} },
    { revision: 1.5, counts: {} }, { revision: Number.MAX_SAFE_INTEGER + 1, counts: {} },
    { revision: 1, counts: [] }, { revision: 1, counts: { '0': 1 } },
    { revision: 1, counts: { '01': 1 } }, { revision: 1, counts: { '9007199254740992': 1 } },
    { revision: 1, counts: { '1': '0' } }, { revision: 1, counts: { '1': -1 } },
    { revision: 1, counts: { '1': Infinity } }, { revision: 1, counts: { '1': 0.5 } }])('拒绝非法快照 %#', (value) => {
    expect(parseInflightSnapshot(value)).toBeNull()
  })
  it('完整稀疏快照、确认零与安全整数可解析', () => {
    expect(parseInflightSnapshot({ revision: 0, counts: {} })).toEqual({ revision: 0, counts: {} })
    expect(parseInflightSnapshot({ revision: 2, counts: { '1': 0, '2': 3 } })?.counts).toEqual({ '1': 0, '2': 3 })
    expect(inflightCount(0)).toBe(0)
    for (const value of [undefined, null, '0', false, -1, NaN, Infinity, 0.1]) expect(inflightCount(value)).toBeNull()
  })
  it('列表仅提供合法数字fallback和limit，不推测默认上限', () => {
    const rows = toAccountRows([{ id: 1, inflight: 0, inflight_limit: 4 },
      { id: 2, inflight: '2', inflight_limit: -1 }, { id: 3 }] as unknown as AccountItem[])
    expect(rows.map((row) => [row.inflight, row.inflightLimit])).toEqual([[0, 4], [null, null], [null, null]])
  })
  it('真实集中stream跨UTF8字节分片和多帧，保留事件协议及同源鉴权头', async () => {
    const text = ': 心跳\n\nevent: inflight\ndata: {"revision":4,"counts":{"1":2}}\n\n' +
      'event: inflight\ndata: bad\n\nevent: other\ndata: {}\n\n' +
      'event: inflight\ndata: {"revision":5,"counts":{}}\n\nevent: reauth\ndata: {}\n\n' +
      'event: unavailable\ndata: {"retry":true}\n\nevent: draining\ndata: {"retry":false}\n\n'
    const bytes = new TextEncoder().encode(text)
    const parts = [bytes.slice(0, 3), bytes.slice(3, 5), bytes.slice(5, 35), bytes.slice(35, 57), bytes.slice(57)]
    const prepared = response(parts)
    const fetch = vi.fn(async () => prepared.response)
    vi.stubGlobal('fetch', fetch)
    const controller = new AbortController()
    const events: InflightEvent[] = []
    await observeXingchiInflight((event) => events.push(event), controller.signal)
    expect(events).toEqual([{ event: 'inflight', snapshot: { revision: 4, counts: { '1': 2 } } },
      { event: 'inflight', snapshot: { revision: 5, counts: {} } }, { event: 'reauth' },
      { event: 'unavailable' }, { event: 'draining' }])
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/xingchi/inflight/stream')
    expect(init.method).toBe('GET'); expect(init.body).toBeUndefined()
    expect(init.credentials).toBe('same-origin'); expect(init.signal).toBe(controller.signal)
    const headers = new Headers(init.headers)
    expect(headers.get('X-Platform')).toBe('xingchi')
    expect(headers.get('Accept')).toContain('text/event-stream')
    expect(headers.has('Authorization')).toBe(false)
    expect(prepared.releaseLock).toHaveBeenCalledTimes(1)
  })
  it.each([401, 403])('集中HTTP错误%s沿用原401处理，不复制认证', async (status) => {
    const unauthorized = vi.fn(); setUnauthorizedHandler(unauthorized)
    vi.stubGlobal('fetch', vi.fn(async () => response([], status).response))
    await expect(observeXingchiInflight(() => undefined, new AbortController().signal)).rejects.toMatchObject({ status })
    expect(unauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0)
    expect(new ApiError(status, '').status).toBe(status)
  })
  it('abort导致读取拒绝仍释放reader锁', async () => {
    const releaseLock = vi.fn()
    const aborted = Object.assign(new Error('aborted'), { name: 'AbortError' })
    let markReading!: () => void
    const reading = new Promise<void>((resolve) => { markReading = resolve })
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => ({ ok: true, headers: new Headers(),
      body: { getReader: () => ({ read: () => new Promise((_resolve, reject) => {
        markReading(); init.signal!.addEventListener('abort', () => reject(aborted), { once: true })
      }), releaseLock }) } }) as unknown as Response))
    const controller = new AbortController()
    const work = observeXingchiInflight(() => undefined, controller.signal)
    await reading; controller.abort()
    await expect(work).rejects.toBe(aborted)
    expect(releaseLock).toHaveBeenCalledTimes(1)
  })
})
