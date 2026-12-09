import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NDropdown, NMessageProvider } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import * as request from '@/api/http'
import * as accounts from '@/api/accounts'
import { usePlatformStore } from '@/stores/platform'
import { setLocale } from '@/i18n'
import type { PlatformSpec } from '@/api/platforms'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(),
  http: vi.fn(), stream: vi.fn(() => new Promise<void>(() => {})) }))
vi.mock('@/api/accounts', async (original) => ({ ...await original<typeof import('@/api/accounts')>(),
  listAccounts: vi.fn(), getTodayUsage: vi.fn() }))
const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() }))
vi.mock('@/composables', async (original) => ({ ...await original<typeof import('@/composables')>(), useToast: () => toast }))
let wrapper: VueWrapper | null = null
const originalMedia = window.matchMedia
const Host = defineComponent({ components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>' })
const receipt = { configured: { account_inflight: 10, base_inflight: 4 },
  persisted: { account_inflight: 10, base_inflight: 4 }, account_effective: 10, base_effective: 4,
  max_inflight: 10, overrides: [{ id: 1, max_in_flight: 3 }] }
async function settle() { await flushPromises(); await nextTick(); await new Promise((resolve) => setTimeout(resolve, 0)); await flushPromises() }
async function mountPage(platform = 'xingchi') {
  const pinia = createPinia(); setActivePinia(pinia)
  const store = usePlatformStore()
  store.items = ['xingchi', 'qoder'].map((id): PlatformSpec => ({ id, label: id, storage_platform: id, enabled: true,
    supports_local_scan: false, auth_mode: '', default_realm: '', notes: '', icon: id, realm_label: '',
    proxied: false, managed: false, quota_unit: 'credits', quota_unit_label: '',
    actions: ['import'], realms: [], realm: '', extra: {} }))
  store.platform = platform; store.realm = ''
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/accounts', component: AccountsPage }] })
  await router.push('/accounts'); await router.isReady()
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } }); await settle()
  return wrapper
}
function more(view: VueWrapper) {
  return view.findAllComponents(NDropdown).find((dropdown) =>
    (dropdown.props('options') as Array<{ key?: string }>).some((item) => item.key === 'refresh-all'))!
}
beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN')
  vi.spyOn(window, 'prompt').mockReturnValue('4')
  vi.mocked(accounts.listAccounts).mockResolvedValue({ items: [], summary: { total: 0, active: 0, disabled: 0,
    available: 0, balance_total: 0, balance_remain: 0, credits_expiring_soon: 0, credits_evergreen: 0,
    credits_expired: 0, expiring_accounts: 0 } })
  vi.mocked(accounts.getTodayUsage).mockResolvedValue({ items: [] })
  vi.mocked(request.http).mockImplementation((async (method: string, path: string, options?: request.HttpOptions) => {
    if (path === '/api/xingchi/concurrency') return method === 'GET' ? receipt : { ok: true, ...receipt,
      applied_to_all: Boolean((options?.body as Record<string, unknown>)?.apply_to_all), cleared_overrides: 0 }
    if (path === '/api/xingchi/reward-status') return { items: [] }
    return { jobs: [] }
  }) as never)
  window.matchMedia = (query) => ({ matches: query.includes('max-width: 640px'), media: query, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = ''; window.matchMedia = originalMedia;
  vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear() })

describe('账号页设置菜单与独立动作', () => {
  it.each([
    { key: 'base-concurrency', body: { base_inflight: 4 } },
    { key: 'concurrency', body: { account_inflight: 4, apply_to_all: true } },
  ])('$key 通过页面菜单发送准确字段，保存不驱动列表或奖励重载', async ({ key, body }) => {
    const view = await mountPage(), menu = more(view)
    expect((menu.props('options') as Array<{ key?: string }>).map((item) => item.key)).toEqual(expect.arrayContaining(['concurrency', 'base-concurrency']))
    const reads = vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/reward-status').length
    menu.vm.$emit('select', key); await settle()
    const writes = vi.mocked(request.http).mock.calls.filter((call) => call[0] === 'PUT' && call[1] === '/api/xingchi/concurrency')
    expect(writes).toHaveLength(1); expect(writes[0]?.[2]?.body).toEqual(body)
    expect(accounts.listAccounts).toHaveBeenCalledTimes(1)
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/reward-status')).toHaveLength(reads)
  })
  it('读取设置期间禁用两个动作，重复选择不重复 GET', async () => {
    const view = await mountPage()
    let finish!: (value: unknown) => void
    const pending = new Promise((resolve) => { finish = resolve })
    vi.mocked(request.http).mockImplementation((async (_method: string, path: string) =>
      path === '/api/xingchi/concurrency' ? pending : { items: [] }) as never)
    const menu = more(view)
    menu.vm.$emit('select', 'base-concurrency'); await nextTick()
    const options = menu.props('options') as Array<{ key?: string; disabled?: boolean }>
    expect(options.filter((item) => ['concurrency', 'base-concurrency'].includes(item.key || '')).every((item) => item.disabled)).toBe(true)
    menu.vm.$emit('select', 'concurrency'); await nextTick()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/concurrency')).toHaveLength(1)
    vi.mocked(window.prompt).mockReturnValue(null); finish(receipt); await settle()
    expect((menu.props('options') as Array<{ key?: string; disabled?: boolean }>).find((item) => item.key === 'base-concurrency')?.disabled).toBe(false)
  })
  it('其它平台不显示星驰设置，伪造选择也不读写该接口', async () => {
    const view = await mountPage('qoder'), menu = more(view)
    const keys = (menu.props('options') as Array<{ key?: string }>).map((item) => item.key)
    expect(keys).not.toContain('concurrency'); expect(keys).not.toContain('base-concurrency')
    menu.vm.$emit('select', 'concurrency'); menu.vm.$emit('select', 'base-concurrency'); await settle()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/concurrency')).toHaveLength(0)
  })
})
