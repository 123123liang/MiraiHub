import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NMessageProvider } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import AccountsTable from '@/pages/accounts/AccountsTable.vue'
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
const originalMedia = window.matchMedia
const Host = defineComponent({ components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>' })

async function settle(): Promise<void> {
  await flushPromises(); await nextTick()
  await new Promise((resolve) => setTimeout(resolve, 0)); await flushPromises()
}

function account(id: number, inflight: number): Record<string, unknown> {
  return {
    id, name: id === 1 ? 'first.account@example.com' : 'second.account@example.com', uid: '', platform: 'xingchi',
    status: 'active', balance_total: 0, balance_remain: 0, model_limits: [], inflight, inflight_limit: 10,
    last_used_at: null, token_supported: false, credits_soonest_expire_at: null,
  }
}

async function mountPage(): Promise<VueWrapper> {
  const pinia = createPinia(); setActivePinia(pinia)
  const store = usePlatformStore()
  store.items = ['xingchi'].map((id): PlatformSpec => ({ id, label: id, storage_platform: id, enabled: true,
    supports_local_scan: false, auth_mode: '', default_realm: '', notes: '', icon: id, realm_label: '',
    proxied: false, managed: false, quota_unit: 'credits', quota_unit_label: '',
    actions: ['import'], realms: [], realm: '', extra: {} }))
  store.platform = 'xingchi'; store.realm = ''
  vi.mocked(accounts.listAccounts).mockResolvedValue({ items: [account(1, 2), account(2, 7)] } as never)
  vi.mocked(accounts.getTodayUsage).mockResolvedValue({ items: [] })
  vi.mocked(request.http).mockImplementation((async (_method: string, path: string) => {
    if (path === '/api/xingchi/reward-status') return { items: [] }
    return { jobs: [] }
  }) as never)
  vi.mocked(request.stream).mockImplementation(((_path: string, _body: unknown, handler: request.StreamHandler<unknown>) => {
    receive = handler
    return new Promise<void>(() => {})
  }) as never)
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/accounts', component: AccountsPage }] })
  await router.push('/accounts'); await router.isReady()
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } })
  await settle()
  return wrapper
}

beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN')
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true)
  window.matchMedia = (query) => ({ matches: false, media: query, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})

afterEach(() => {
  wrapper?.unmount(); wrapper = null
  document.body.innerHTML = ''
  window.matchMedia = originalMedia
  vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear()
})

describe('星驰账号页实时 meters', () => {
  it('邮箱主显示、#id 副显示、并发/额度列存在', async () => {
    const view = await mountPage()
    expect(view.findAll('.acc-cell__name').map((item) => item.text())).toEqual([
      'second.account@example.com', 'first.account@example.com',
    ])
    expect(view.findAll('.acc-cell__id').map((item) => item.text())).toEqual(['#2', '#1'])
    expect(view.findAll('.acc-inflight').map((item) => item.text())).toEqual(['7/10', '2/10'])
    expect(view.findAll('.acc-quota')).toHaveLength(2)
    expect(view.findAll('.acc-bal-meter')).toHaveLength(2)
    expect(view.find('.acc-expire').exists()).toBe(false)
  })

  it('meters 事件更新余额/今日/额度/并发，且不额外取列表', async () => {
    const view = await mountPage()
    const beforeList = vi.mocked(accounts.listAccounts).mock.calls.length
    const beforeUsage = vi.mocked(accounts.getTodayUsage).mock.calls.length
    receive({
      revision: 'm-1', generated_at: '2026-12-08T18:50:00+08:00', accounts: [
        { account_id: 1, balance: 100, balance_synced_at: '2026-12-08T18:49:00+08:00', balance_estimated: false,
          today_credits: 100, today_requests: 5, today_failed: 1, today_source: 'site',
          next_tier_spend: 600, next_tier_rebate: 300, tier_gap: 500, tier_known: true, tier_maxed: false,
          tickets: 0, tickets_total: 2, tickets_used: 2, tickets_known: true, boxes: 1,
          consume_per_ticket: 500, consumed_toward_next: 410, ticket_gap: 90, ticket_pending: false,
          observed_at: '2026-12-08T18:49:30+08:00', data_source: 'live', estimated: false,
          inflight: 3, inflight_limit: 10, status: 'active', health: 'normal', health_reason: '',
          last_used_at: null, welfare_reset_at: null, lottery_reset_at: null },
        { account_id: 2, balance: 50, balance_synced_at: '2026-12-08T18:49:00+08:00', balance_estimated: false,
          today_credits: 20, today_requests: 2, today_failed: 0, today_source: 'site',
          next_tier_spend: 600, next_tier_rebate: 300, tier_gap: 300, tier_known: true, tier_maxed: false,
          tickets: 1, tickets_total: 2, tickets_used: 1, tickets_known: true, boxes: 0,
          consume_per_ticket: 500, consumed_toward_next: 100, ticket_gap: 400, ticket_pending: false,
          observed_at: '2026-12-08T18:49:30+08:00', data_source: 'live', estimated: false,
          inflight: 1, inflight_limit: 10, status: 'active', health: 'normal', health_reason: '',
          last_used_at: null, welfare_reset_at: null, lottery_reset_at: null },
      ],
    }, { event: 'meters', raw: '' })
    await settle()
    // 默认 id desc：第二行（id=2）在前，比例尺最大 100。
    expect(view.findAll('.acc-bal-meter__num').map((item) => item.text())).toEqual(['50', '100'])
    const widths = view.findAll('.acc-bal-meter__bar i').map((item) => (item.element as HTMLElement).style.width)
    expect(widths).toEqual(['50%', '100%'])
    expect(view.findAll('.acc-today').map((item) => item.text())).toEqual(['20', '100'])
    expect(view.findAll('.acc-quota').map((item) => item.text()).join('\n')).toContain('累计 1/2')
    expect(view.findAll('.acc-quota').map((item) => item.text()).join('\n')).toContain('累计 0/2')
    expect(view.findAll('.acc-inflight').map((item) => item.text())).toEqual(['1/10', '3/10'])
    expect(vi.mocked(accounts.listAccounts).mock.calls.length).toBe(beforeList)
    expect(vi.mocked(accounts.getTodayUsage).mock.calls.length).toBe(beforeUsage)
  })

  it('真实点击并发表头也按三态循环（经过 Naive UI sorter）', async () => {
    const view = await mountPage()
    const table = view.findComponent(AccountsTable)
    const header = () => view.findAll('.n-data-table-th').find((item) => item.text().includes('并发'))
    expect(table.props('sortBy')).toBe('id')
    await header()!.trigger('click'); await settle()
    expect(table.props('sortBy')).toBe('inflight'); expect(table.props('sortOrder')).toBe('desc')
    await header()!.trigger('click'); await settle()
    expect(table.props('sortBy')).toBe('inflight'); expect(table.props('sortOrder')).toBe('asc')
    await header()!.trigger('click'); await settle()
    expect(table.props('sortBy')).toBe('id'); expect(table.props('sortOrder')).toBe('desc')
  })

  it('未知额度显示 —，不伪装成已满档；未知余额不画条', async () => {
    const view = await mountPage()
    receive({
      revision: 'm-unknown', generated_at: null, accounts: [
        { account_id: 1, balance: null, balance_known: false, balance_synced_at: null,
          balance_estimated: false, today_credits: 0, today_requests: 0, today_failed: 0,
          today_source: 'local', next_tier_spend: null, next_tier_rebate: null, tier_gap: null,
          tier_known: false, tier_maxed: false, tickets: null, tickets_total: 0, tickets_used: 0,
          tickets_known: false, boxes: null, consume_per_ticket: null, consumed_toward_next: null,
          ticket_gap: null, ticket_pending: false, observed_at: null, data_source: 'local',
          estimated: true, inflight: 0, inflight_limit: 10, status: 'active', health: 'normal',
          health_reason: '', last_used_at: null, welfare_reset_at: null, lottery_reset_at: null },
        { account_id: 2, balance: 50, balance_synced_at: '2026-12-08T19:00:00+08:00',
          balance_estimated: false, today_credits: 20, today_requests: 2, today_failed: 0,
          today_source: 'site', next_tier_spend: 600, next_tier_rebate: 300, tier_gap: 300,
          tier_known: true, tier_maxed: false, tickets: 1, tickets_total: 2, tickets_used: 1,
          tickets_known: true, boxes: 0, consume_per_ticket: 500, consumed_toward_next: 100,
          ticket_gap: 400, ticket_pending: false, observed_at: '2026-12-08T19:00:00+08:00',
          data_source: 'live', estimated: false, inflight: 1, inflight_limit: 10,
          status: 'active', health: 'normal', health_reason: '', last_used_at: null,
          welfare_reset_at: null, lottery_reset_at: null },
      ],
    }, { event: 'meters', raw: '' })
    await settle()
    const quotaText = view.findAll('.acc-quota').map((item) => item.text()).join('\n')
    expect(quotaText).not.toContain('已满档')
    expect(quotaText).toContain('—')
    expect(view.findAll('.acc-bal-meter__bar')).toHaveLength(1)
  })

  it('并发列三态：多到少 → 少到多 → 默认', async () => {
    const view = await mountPage()
    const table = view.findComponent(AccountsTable)
    expect(table.props('sortBy')).toBe('id')
    table.vm.$emit('sorter', { columnKey: 'inflight', order: 'ascend' }); await settle()
    expect(table.props('sortBy')).toBe('inflight'); expect(table.props('sortOrder')).toBe('desc')
    table.vm.$emit('sorter', { columnKey: 'inflight', order: 'ascend' }); await settle()
    expect(table.props('sortBy')).toBe('inflight'); expect(table.props('sortOrder')).toBe('asc')
    table.vm.$emit('sorter', { columnKey: 'inflight', order: 'ascend' }); await settle()
    expect(table.props('sortBy')).toBe('id'); expect(table.props('sortOrder')).toBe('desc')
  })
})
