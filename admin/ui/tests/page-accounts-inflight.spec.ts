import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NMessageProvider } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import AccountsTable from '@/pages/accounts/AccountsTable.vue'
import { DataTable } from '@/components'
import * as accounts from '@/api/accounts'
import * as request from '@/api/http'
import { usePlatformStore } from '@/stores/platform'
import { setLocale } from '@/i18n'
import type { PlatformSpec } from '@/api/platforms'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn(), stream: vi.fn() }))
vi.mock('@/api/accounts', async (original) => ({ ...await original<typeof import('@/api/accounts')>(), listAccounts: vi.fn(), getTodayUsage: vi.fn() }))
const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() }))
vi.mock('@/composables', async (original) => ({ ...await original<typeof import('@/composables')>(), useToast: () => toast }))
let wrapper: VueWrapper | null = null
let receive!: request.StreamHandler<unknown>
let signal!: AbortSignal
const originalMedia = window.matchMedia
const Host = defineComponent({ components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>' })
async function settle() { await flushPromises(); await nextTick(); await new Promise((resolve) => setTimeout(resolve, 0)); await flushPromises() }
async function mountPage(platform = 'xingchi') {
  const pinia = createPinia(); setActivePinia(pinia)
  const store = usePlatformStore()
  store.items = ['xingchi', 'qoder'].map((id): PlatformSpec => ({ id, label: id, storage_platform: id, enabled: true,
    supports_local_scan: false, auth_mode: '', default_realm: '', notes: '', icon: id, realm_label: '',
    proxied: false, managed: false, quota_unit: 'credits', quota_unit_label: '',
    actions: ['import'], realms: [], realm: '', extra: {} }))
  store.platform = platform; store.realm = ''
  vi.mocked(accounts.listAccounts).mockResolvedValue({ items: [1, 2].map((id) => ({ id, name: '', uid: '', platform,
    status: 'active', balance_total: 10, balance_remain: 10, model_limits: [], inflight: id === 1 ? 2 : 7, inflight_limit: 8 })) } as never)
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/accounts', component: AccountsPage }] })
  await router.push('/accounts'); await router.isReady()
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } }); await settle()
  return { view: wrapper, store }
}
beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN')
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true)
  vi.mocked(accounts.getTodayUsage).mockResolvedValue({ items: [] })
  vi.mocked(request.http).mockImplementation((async (_method: string, path: string) => {
    if (path === '/api/xingchi/reward-status') return { items: [{ account_id: 1, claimed_today: true }] }
    return { jobs: [] }
  }) as never)
  vi.mocked(request.stream).mockImplementation(((_path: string, _body: unknown, handler: request.StreamHandler<unknown>, abort: AbortSignal) => {
    receive = handler; signal = abort; return new Promise<void>(() => {})
  }) as never)
  window.matchMedia = (query) => ({ matches: query.includes('max-width: 640px'), media: query, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = ''; window.matchMedia = originalMedia; vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear() })

describe('账号页集中在途订阅', () => {
  it('全表仅一流，更新叶子DOM且不重建rows/columns或额外取列表/奖励/用量', async () => {
    const { view } = await mountPage()
    const table = view.findComponent(AccountsTable), data = view.findComponent(DataTable)
    const rows = table.props('rows'), columns = data.props('columns')
    const balances = view.findAll('.acc-bal-meter').map((item) => item.element)
    const rewards = view.findAll('.acc-reward__chip').map((item) => item.element)
    const beforeHttp = vi.mocked(request.http).mock.calls.length
    expect(request.stream).toHaveBeenCalledTimes(1)
    expect(view.findAll('.acc-inflight').map((item) => item.text())).toEqual(['7/8', '2/8'])
    receive({ revision: 9, counts: { '1': 1 } }, { event: 'inflight', raw: '' }); await settle()
    expect(view.findAll('.acc-inflight').map((item) => item.text())).toEqual(['0/8', '1/8'])
    expect(table.props('rows')).toBe(rows); expect(data.props('columns')).toBe(columns)
    view.findAll('.acc-bal-meter').forEach((item, index) => expect(item.element).toBe(balances[index]))
    view.findAll('.acc-reward__chip').forEach((item, index) => expect(item.element).toBe(rewards[index]))
    expect(accounts.listAccounts).toHaveBeenCalledTimes(1)
    expect(accounts.getTodayUsage).toHaveBeenCalledTimes(1)
    expect(vi.mocked(request.http).mock.calls).toHaveLength(beforeHttp)
    expect(request.stream).toHaveBeenCalledTimes(1)
    receive({}, { event: 'unavailable', raw: '' }); await settle()
    expect(signal.aborted).toBe(true)
    expect(view.findAll('.acc-inflight').map((item) => item.text())).toEqual(['7/8', '2/8'])
  })
  it('切平台同步取消旧流，旧回调不影响新上下文', async () => {
    const { view, store } = await mountPage()
    const oldReceive = receive, oldSignal = signal
    store.setCurrent('qoder', ''); expect(oldSignal.aborted).toBe(true)
    await settle(); const before = view.findAll('.acc-inflight').map((item) => item.text())
    oldReceive({ revision: 10, counts: { '1': 99 } }, { event: 'inflight', raw: '' }); await settle()
    expect(view.findAll('.acc-inflight').map((item) => item.text())).toEqual(before)
    expect(request.stream).toHaveBeenCalledTimes(1)
  })
  it('其它平台不订阅、不显示徽标，卸载取消星驰流', async () => {
    const { view } = await mountPage('qoder')
    expect(request.stream).not.toHaveBeenCalled(); expect(view.find('.acc-inflight').exists()).toBe(false)
    view.unmount(); wrapper = null
    await mountPage(); const current = signal
    wrapper!.unmount(); wrapper = null; expect(current.aborted).toBe(true)
  })
})
