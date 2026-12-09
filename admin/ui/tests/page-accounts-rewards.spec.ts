import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NDropdown, NMessageProvider } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import AccountsTable from '@/pages/accounts/AccountsTable.vue'
import * as accounts from '@/api/accounts'
import * as request from '@/api/http'
import { usePlatformStore } from '@/stores/platform'
import { setLocale } from '@/i18n'
import type { PlatformSpec } from '@/api/platforms'

const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() }))
const confirm = vi.hoisted(() => vi.fn())
vi.mock('@/composables', async (original) => ({ ...await original<typeof import('@/composables')>(),
  useToast: () => toast, useConfirm: () => confirm }))
vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn(), stream: vi.fn(() => new Promise<void>(() => {})) }))
vi.mock('@/api/accounts', async (original) => ({ ...await original<typeof import('@/api/accounts')>(), listAccounts: vi.fn(), getTodayUsage: vi.fn() }))
let wrapper: VueWrapper | null = null
let rewardReply: unknown
let redeemReply: unknown
let checkinReply: unknown
const originalMedia = window.matchMedia
const Host = defineComponent({ components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>' })
async function settle() { await flushPromises(); await nextTick(); await new Promise((resolve) => setTimeout(resolve, 0)); await flushPromises() }
async function mountPage() {
  const pinia = createPinia(); setActivePinia(pinia)
  const store = usePlatformStore()
  store.items = [{ id: 'xingchi', label: '星驰', storage_platform: 'xingchi', enabled: true, auth_mode: 'import-only', supports_local_scan: false,
    default_realm: '', notes: '', icon: 'xingchi', realm_label: '', proxied: false, managed: false,
    quota_unit: 'credits', quota_unit_label: '',
    actions: ['browser-login', 'random-register', 'import'], realms: [], realm: '', extra: {} },
  { id: 'qoder', label: 'Qoder', storage_platform: 'qoder', enabled: true,
    supports_local_scan: false, auth_mode: '', default_realm: '', notes: '', icon: 'qoder', realm_label: '',
    proxied: false, managed: false, quota_unit: 'credits', quota_unit_label: '',
    actions: ['import'], realms: [], realm: '', extra: {} }] satisfies PlatformSpec[]
  store.platform = 'xingchi'; store.realm = ''
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/accounts', component: AccountsPage }] })
  await router.push('/accounts'); await router.isReady()
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } }); await settle()
  return { view: wrapper, store }
}
beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN')
  confirm.mockResolvedValue(true)
  vi.mocked(accounts.listAccounts).mockResolvedValue({ items: [{ id: 1, name: '', uid: '', platform: 'xingchi', status: 'active',
    balance_total: 0, balance_remain: 0, model_limits: [] }] } as never)
  vi.mocked(accounts.getTodayUsage).mockResolvedValue({ items: [] })
  rewardReply = { items: [{ account_id: 1, claimed_today: true, tickets_available: 0, boxes_available: null }] }
  redeemReply = { ok: true, drawn: 0, boxes: 0 }
  checkinReply = { ok: false }
  vi.mocked(request.http).mockImplementation((async (method: string, path: string) => {
    if (path === '/api/xingchi/reward-status') { if (rewardReply instanceof Error) throw rewardReply; return rewardReply }
    if (path === '/api/accounts/1/task') return { supported: true, ok: true, summary: '' }
    if (method === 'POST' && path === '/api/xingchi/redeem/1') return redeemReply
    if (method === 'POST' && path === '/api/xingchi/checkin-all') return checkinReply
    return { jobs: [] }
  }) as never)
  window.matchMedia = (query) => ({ matches: query.includes('max-width: 640px'), media: query, onchange: null,
    addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = ''; window.matchMedia = originalMedia; vi.unstubAllGlobals(); localStorage.clear() })

describe('账号列表与奖励旁路', () => {
  it('奖励永不 resolve 仍结束列表加载并显示账号', async () => {
    rewardReply = new Promise(() => {})
    const { view } = await mountPage()
    const table = view.findComponent(AccountsTable)
    expect(table.exists()).toBe(true)
    expect(table.props('rows')).toHaveLength(1)
    expect(table.props('loading')).toBe(false)
  })
  it('奖励失败不会隐藏表格，历史读数有明确标旧', async () => {
    const { view } = await mountPage()
    const table = view.findComponent(AccountsTable)
    rewardReply = new Error('unavailable')
    table.vm.$emit('reload'); await settle()
    expect(table.props('rows')).toHaveLength(1)
    expect(table.props('rewardCells')?.get(1)?.stale).toBe(true)
    expect(view.find('.acc-reward-note').exists()).toBe(true)
  })
  it('切至其它平台清理奖励投影，不继续请求奖励', async () => {
    const { view, store } = await mountPage()
    const before = vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/reward-status').length
    store.setCurrent('qoder', ''); await settle()
    expect(view.findComponent(AccountsTable).props('showReward')).toBe(false)
    expect(view.findComponent(AccountsTable).props('rewardCells')?.size).toBe(0)
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/reward-status')).toHaveLength(before)
  })
  it('行内单号签到仍走通用 task；单号兑奖只发目标 ID', async () => {
    const { view } = await mountPage()
    const table = view.findComponent(AccountsTable)
    const row = table.props('rows')[0]!
    expect(row.features.checkin).toBe(true)
    table.vm.$emit('action', row, 'checkin'); await settle()
    expect(request.http).toHaveBeenCalledWith('POST', '/api/accounts/1/task', { body: { task: 'checkin' } })
    table.vm.$emit('action', row, 'redeem'); await settle()
    expect(request.http).toHaveBeenCalledWith('POST', '/api/xingchi/redeem/1')
  })
  it('切作用域后单号兑奖旧响应不弹提示或额外重载', async () => {
    let resolve!: (value: unknown) => void
    redeemReply = new Promise((done) => { resolve = done })
    const { view, store } = await mountPage()
    const table = view.findComponent(AccountsTable)
    table.vm.$emit('action', table.props('rows')[0]!, 'redeem'); await settle()
    store.setCurrent('qoder', ''); await settle()
    const reads = vi.mocked(accounts.listAccounts).mock.calls.length
    resolve({ ok: true, drawn: 1, boxes: 0 }); await settle()
    expect(toast.success).not.toHaveBeenCalled()
    expect(vi.mocked(accounts.listAccounts)).toHaveBeenCalledTimes(reads)
  })
  it('一键签到在途时重复选择只启动一次；兑奖取消不发请求', async () => {
    let resolve!: (value: unknown) => void
    checkinReply = new Promise((done) => { resolve = done })
    const { view } = await mountPage()
    const checkinButton = view.findAll('button').find((item) => item.text().includes('一键签到'))!
    await checkinButton.trigger('click')
    await checkinButton.trigger('click')
    await settle()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/checkin-all')).toHaveLength(1)
    resolve({ ok: false }); await settle()
    confirm.mockResolvedValueOnce(false)
    const redeemButton = view.findAll('button').find((item) => item.text().includes('一键兑奖'))!
    await redeemButton.trigger('click'); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/xingchi/redeem-all')).toBe(false)
  })
})
