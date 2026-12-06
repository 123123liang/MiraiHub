/** The only replaced boundary is fetch; the page, HTTP parser and observer remain real. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NMessageProvider } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import AccountsTable from '@/pages/accounts/AccountsTable.vue'
import { DataTable } from '@/components'
import { setHeaderProvider } from '@/api/http'
import { usePlatformStore } from '@/stores/platform'
import { setLocale } from '@/i18n'
import type { PlatformSpec } from '@/api/platforms'

interface OpenStream { controller: ReadableStreamDefaultController<Uint8Array>; signal: AbortSignal }
const calls: Array<{ path: string; init: RequestInit }> = []
let open: OpenStream | null = null
let wrapper: VueWrapper | null = null
const originalMedia = window.matchMedia
const Host = defineComponent({ components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>' })
function json(body: unknown): Response {
  return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }),
    text: async () => JSON.stringify(body) } as Response
}
async function settle() { await flushPromises(); await nextTick(); await flushPromises() }
function count(path: string): number { return calls.filter((call) => call.path === path).length }
function readCounts() {
  return ['/api/accounts', '/api/logs/summary', '/api/xingchi/reward-status'].map(count)
}
function send(text: string, cuts: number[] = []): void {
  if (!open) throw new Error('stream not open')
  const bytes = new TextEncoder().encode(text)
  let from = 0
  for (const to of [...cuts, bytes.length]) {
    open.controller.enqueue(bytes.slice(from, to)); from = to
  }
}
const frame = (revision: number, counts: Record<string, number>) =>
  'event: inflight\ndata: ' + JSON.stringify({ revision, counts }) + '\n\n'

beforeEach(async () => {
  calls.length = 0; open = null; await setLocale('zh-CN')
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true)
  window.matchMedia = (query) => ({ matches: query.includes('max-width: 640px'), media: query, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = String(input).split('?')[0]!
    calls.push({ path, init })
    if (path === '/api/xingchi/inflight/stream') {
      if (!init.signal) throw new Error('missing signal')
      let controller!: ReadableStreamDefaultController<Uint8Array>
      const body = new ReadableStream<Uint8Array>({ start(value) { controller = value } })
      const signal = init.signal
      open = { controller, signal }
      signal.addEventListener('abort', () => controller.error(Object.assign(new Error('aborted'), { name: 'AbortError' })), { once: true })
      return { ok: true, status: 200, headers: new Headers({ 'content-type': 'text/event-stream' }), body } as Response
    }
    if (path === '/api/accounts') return json({ items: [{ id: 1, name: '', uid: '', platform: 'xingchi', status: 'active',
      balance_total: 10, balance_remain: 10, model_limits: [], inflight: 4, inflight_limit: 8 }] })
    if (path === '/api/logs/summary') return json({ items: [] })
    if (path === '/api/xingchi/reward-status') return json({ items: [{ account_id: 1, claimed_today: true, tickets_available: 0 }] })
    if (path === '/api/xingchi/jobs/running') return json({ jobs: [] })
    if (path === '/api/xingchi/autofill') return json({ config: { enabled: false, target: 10,
      max_per_round: 10, min_interval_s: 300, cleanup_inactive: true, cleanup_mode: 'disable' },
      usable: 1, usable_db: 1, gap: 9 })
    throw new Error('unexpected request')
  }))
})
afterEach(async () => {
  wrapper?.unmount(); wrapper = null; await settle()
  document.body.innerHTML = ''; window.matchMedia = originalMedia
  setHeaderProvider(null); vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear()
})

describe('真实HTTP流至账号叶子链路', () => {
  it('字节分片经真实parser/adapter/composable更新真实badge，稀疏和旧帧不增取数', async () => {
    const pinia = createPinia(); setActivePinia(pinia)
    const store = usePlatformStore()
    store.items = [{ id: 'xingchi', label: 'xingchi', storage_platform: 'xingchi', enabled: true, actions: ['import'],
      supports_local_scan: false, auth_mode: '', default_realm: '', notes: '', icon: 'xingchi', realm_label: '',
      proxied: false, managed: false, quota_unit: 'credits', quota_unit_label: '',
      realms: [], realm: '', extra: {} }] satisfies PlatformSpec[]
    store.platform = 'xingchi'; store.realm = ''; store.loaded = true
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/accounts', component: AccountsPage }] })
    await router.push('/accounts'); await router.isReady()
    wrapper = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } }); await settle()
    expect(count('/api/xingchi/inflight/stream')).toBe(1)
    expect(readCounts()).toEqual([1, 1, 1])
    const baseline = readCounts(), totalCalls = calls.length
    const table = wrapper.findComponent(AccountsTable), data = wrapper.findComponent(DataTable)
    const rows = table.props('rows'), columns = data.props('columns')
    const badge = wrapper.find('.acc-inflight').element
    const balance = wrapper.find('.acc-balance').element, reward = wrapper.find('.acc-reward').element
    expect(wrapper.find('.acc-inflight').text()).toBe('并发 4')

    // The split occurs inside a UTF8 comment and inside the following numeric payload.
    send(': 心跳\n\n' + frame(10, { '1': 2 }), [3, 5, 19, 34]); await settle()
    expect(wrapper.find('.acc-inflight').text()).toBe('并发 2')
    expect(readCounts()).toEqual(baseline)
    send(frame(11, { '1': 3 }), [9, 24]); await settle()
    expect(wrapper.find('.acc-inflight').text()).toBe('并发 3')
    expect(readCounts()).toEqual(baseline)

    // Two complete frames in one byte chunk: sparse zero must survive an older frame.
    send(frame(12, {}) + frame(11, { '1': 9 })); await settle()
    expect(wrapper.find('.acc-inflight').text()).toBe('并发 0')
    expect(wrapper.find('.acc-inflight').element).toBe(badge)
    expect(table.props('rows')).toBe(rows); expect(data.props('columns')).toBe(columns)
    expect(wrapper.find('.acc-balance').element).toBe(balance)
    expect(wrapper.find('.acc-reward').element).toBe(reward)
    expect(readCounts()).toEqual(baseline); expect(calls).toHaveLength(totalCalls)
    expect(count('/api/xingchi/inflight/stream')).toBe(1)
    const current = open!
    wrapper.unmount(); wrapper = null; expect(current.signal.aborted).toBe(true)
    await settle(); expect(calls).toHaveLength(totalCalls)
  })
})
