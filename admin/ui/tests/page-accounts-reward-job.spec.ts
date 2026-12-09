import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { KeepAlive, defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NDropdown, NMessageProvider } from 'naive-ui'
import AccountsPage from '@/pages/AccountsPage.vue'
import AccountsJobBar from '@/pages/accounts/AccountsJobBar.vue'
import * as accounts from '@/api/accounts'
import * as request from '@/api/http'
import { usePlatformStore } from '@/stores/platform'
import { setLocale } from '@/i18n'
import type { PlatformSpec } from '@/api/platforms'

const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() }))
const confirm = vi.hoisted(() => vi.fn())
vi.mock('@/composables', async (original) => ({ ...await original<typeof import('@/composables')>(),
  useToast: () => toast, useConfirm: () => confirm }))
vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
vi.mock('@/api/accounts', async (original) => ({ ...await original<typeof import('@/api/accounts')>(), listAccounts: vi.fn(), getTodayUsage: vi.fn() }))

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
let wrapper: VueWrapper | null = null
let checkinReply: unknown
let redeemReply: unknown
let restoreReply: unknown
const polls = new Map<string, unknown>()
const originalMedia = window.matchMedia
const Host = defineComponent({ components: { KeepAlive, RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view v-slot="{ Component }"><keep-alive><component :is="Component" /></keep-alive></router-view></n-dialog-provider></n-message-provider></n-config-provider>' })
async function settle() { await flushPromises(); await nextTick(); await flushPromises() }
async function mountPage() {
  const pinia = createPinia(); setActivePinia(pinia)
  const store = usePlatformStore()
  store.items = [{ id: 'xingchi', label: '星驰', storage_platform: 'xingchi', enabled: true, auth_mode: 'import-only', supports_local_scan: false,
    default_realm: '', notes: '', icon: 'xingchi', realm_label: '', proxied: false, managed: false,
    quota_unit: 'credits', quota_unit_label: '',
    actions: ['import'], realms: [], realm: '', extra: {} },
  { id: 'qoder', label: 'Qoder', storage_platform: 'qoder', enabled: true,
    supports_local_scan: false, auth_mode: '', default_realm: '', notes: '', icon: 'qoder', realm_label: '',
    proxied: false, managed: false, quota_unit: 'credits', quota_unit_label: '',
    actions: ['import'], realms: [], realm: '', extra: {} }] satisfies PlatformSpec[]
  store.platform = 'xingchi'; store.realm = ''
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/accounts', component: AccountsPage },
    { path: '/other', component: defineComponent({ render: () => null }) }] })
  await router.push('/accounts'); await router.isReady()
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [pinia, router] } }); await settle()
  return { view: wrapper, store, router }
}
async function select(view: VueWrapper, key: string) {
  const header: Record<string, string> = { 'checkin-all': '一键签到', 'redeem-all': '一键兑奖' }
  if (header[key]) {
    const button = view.findAll('button').find((item) => item.text().includes(header[key]))
    if (!button) throw new Error('missing header action: ' + header[key])
    await button.trigger('click')
    return
  }
  const more = view.findAllComponents(NDropdown).find((item) =>
    (item.props('options') as Array<{ key?: string }>).some((option) => option.key === key))
  if (!more) throw new Error('missing menu action: ' + key)
  more.vm.$emit('select', key)
}
function finished(job_id: string, key = 'xingchi-checkin') {
  return { job_id, key, title: 'discarded', status: 'finished', total: 2, done: 2, percent: 100,
    items: [{ id: 41, email: 'discarded', state: 'ok', checkin: 'ok', amount: 2, drawn: 0, boxes: 0, balance: 2, error: '' },
      { id: 42, email: 'discarded', state: 'error', checkin: 'failed', amount: 0, drawn: 0, boxes: 0, balance: null, error: 'discarded' }],
    result: { ok: 1, total: 2 } }
}
function pollSignal(jobId: string) {
  return vi.mocked(request.http).mock.calls.find((call) => call[1] === '/api/accounts/job/' + jobId)![2]!.signal!
}
beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN'); polls.clear()
  checkinReply = { ok: true, job_id: 'job-a', total: 2 }; redeemReply = { ok: true, job_id: 'job-b', total: 2 }
  restoreReply = { jobs: [] }; confirm.mockResolvedValue(true)
  vi.mocked(accounts.listAccounts).mockResolvedValue({ items: [{ id: 41, name: '', uid: '', platform: 'xingchi', status: 'active',
    balance_total: 0, balance_remain: 0, model_limits: [] }] } as never)
  vi.mocked(accounts.getTodayUsage).mockResolvedValue({ items: [] })
  vi.mocked(request.http).mockImplementation((async (method: string, path: string) => {
    if (path === '/api/xingchi/reward-status') return { items: [] }
    if (path === '/api/xingchi/jobs/running') return restoreReply
    if (method === 'POST' && path === '/api/xingchi/checkin-all') return checkinReply
    if (method === 'POST' && path === '/api/xingchi/redeem-all') return redeemReply
    if (method === 'POST' && path === '/api/accounts/refresh-batch') return { job_id: 'job-c', status: 'running', total: 1 }
    if (path.startsWith('/api/accounts/job/')) return polls.get(path.slice('/api/accounts/job/'.length)) ?? new Promise(() => {})
    return {}
  }) as never)
  window.matchMedia = (query) => ({ matches: false, media: query, onchange: null, addListener() {}, removeListener() {},
    addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = ''; window.matchMedia = originalMedia; vi.unstubAllGlobals(); localStorage.clear() })

describe('账号页奖励任务生命周期', () => {
  it.each(['resolve', 'reject'] as const)('切平台解绑已启动的奖励轮询，迟到 %s 不更新或重载', async (outcome) => {
    const pending = deferred<unknown>(); polls.set('job-a', pending.promise)
    const { view, store } = await mountPage(); await select(view, 'checkin-all'); await settle()
    const signal = pollSignal('job-a')
    store.setCurrent('qoder', ''); await settle()
    const reads = vi.mocked(accounts.listAccounts).mock.calls.length
    expect(signal.aborted).toBe(true)
    if (outcome === 'resolve') pending.resolve(finished('job-a'))
    else pending.reject(new Error('unavailable'))
    await settle()
    expect(toast.success).not.toHaveBeenCalled(); expect(toast.error).not.toHaveBeenCalled()
    expect(accounts.listAccounts).toHaveBeenCalledTimes(reads)
    expect(view.findComponent(AccountsJobBar).exists()).toBe(false)
  })

  it('旧任务完成不阻止新奖励任务，真实失败项产生安全汇总', async () => {
    const old = deferred<unknown>(); const current = deferred<unknown>()
    polls.set('job-a', old.promise); polls.set('job-b', current.promise)
    const { view } = await mountPage(); await select(view, 'checkin-all'); await settle()
    await select(view, 'redeem-all'); await settle()
    expect(pollSignal('job-a').aborted).toBe(true)
    const reads = vi.mocked(accounts.listAccounts).mock.calls.length
    old.resolve(finished('job-a')); await settle()
    expect(toast.success).not.toHaveBeenCalled(); expect(toast.error).not.toHaveBeenCalled()
    expect(accounts.listAccounts).toHaveBeenCalledTimes(reads)
    expect(pollSignal('job-b').aborted).toBe(false)
    current.resolve(finished('job-b', 'xingchi-redeem')); await settle()
    expect(toast.error).toHaveBeenCalledTimes(1)
    expect(toast.error).toHaveBeenCalledWith('奖励任务：成功 1，失败 1，未完成 0')
    expect(accounts.listAccounts).toHaveBeenCalledTimes(reads + 1)
    expect(view.text()).not.toContain('discarded')
    expect(view.findComponent(AccountsJobBar).props('title')).toBe('一键兑奖')
  })

  it('普通任务替换奖励绑定后，切平台不误停普通任务', async () => {
    const old = deferred<unknown>(); const ordinary = deferred<unknown>()
    polls.set('job-a', old.promise); polls.set('job-c', ordinary.promise)
    const { view, store } = await mountPage(); await select(view, 'checkin-all'); await settle()
    await select(view, 'refresh-all'); await settle()
    const signal = pollSignal('job-c')
    store.setCurrent('qoder', ''); await settle()
    expect(signal.aborted).toBe(false)
    old.resolve(finished('job-a')); await settle()
    expect(toast.error).not.toHaveBeenCalled()
    ordinary.resolve({ job_id: 'job-c', key: 'refresh', title: 'Refresh', status: 'finished', done: 1, total: 1, result: { summary: 'complete' } }); await settle()
    expect(toast.success).toHaveBeenCalledTimes(1)
    expect(toast.success).toHaveBeenCalledWith('complete')
  })

  it('KeepAlive 离开取消轮询，未遵守取消信号的完成结果不弹提示或重载', async () => {
    const pending = deferred<unknown>(); polls.set('job-a', pending.promise)
    const { view, router } = await mountPage(); await select(view, 'checkin-all'); await settle()
    const signal = pollSignal('job-a')
    await router.push('/other'); await settle()
    const reads = vi.mocked(accounts.listAccounts).mock.calls.length
    expect(signal.aborted).toBe(true)
    pending.resolve(finished('job-a')); await settle()
    expect(toast.success).not.toHaveBeenCalled(); expect(toast.error).not.toHaveBeenCalled()
    expect(accounts.listAccounts).toHaveBeenCalledTimes(reads)
  })

  it('离开后 POST 回执不会重新绑定奖励任务', async () => {
    const pending = deferred<unknown>(); checkinReply = pending.promise
    const { view, router } = await mountPage(); await select(view, 'checkin-all'); await settle()
    await router.push('/other'); await settle()
    pending.resolve({ ok: true, job_id: 'job-a', total: 2 }); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-a')).toBe(false)
    expect(toast.success).not.toHaveBeenCalled(); expect(toast.error).not.toHaveBeenCalled()
  })

  it('恢复接口迟到的奖励任务不绑定到已切换的平台', async () => {
    const pending = deferred<unknown>(); restoreReply = pending.promise
    const { store } = await mountPage(); store.setCurrent('qoder', ''); await settle()
    pending.resolve({ jobs: [{ job_id: 'job-a', key: 'xingchi-checkin', title: 'discarded' }] }); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-a')).toBe(false)
    expect(toast.info).not.toHaveBeenCalled()
  })

  it('卸载后恢复接口的慢回执不重新启动奖励轮询', async () => {
    const pending = deferred<unknown>(); restoreReply = pending.promise
    await mountPage(); wrapper!.unmount(); wrapper = null
    pending.resolve({ jobs: [{ job_id: 'job-a', key: 'xingchi-checkin' }] }); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-a')).toBe(false)
    expect(toast.info).not.toHaveBeenCalled()
  })

  it('恢复接口的旧奖励任务不替换后来启动的普通任务', async () => {
    const pending = deferred<unknown>(); restoreReply = pending.promise
    const { view } = await mountPage(); await select(view, 'refresh-all'); await settle()
    pending.resolve({ jobs: [{ job_id: 'job-a', key: 'xingchi-checkin' }] }); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-a')).toBe(false)
    expect(pollSignal('job-c').aborted).toBe(false)
  })

  it.each(['xingchi-register-00000000', 'xingchi-login-00000000'])('旧恢复 %s 不替换后来已绑定的奖励任务', async (key) => {
    const restore = deferred<unknown>(); const current = deferred<unknown>()
    restoreReply = restore.promise; polls.set('job-a', current.promise)
    const { view } = await mountPage(); await select(view, 'checkin-all'); await settle()
    const signal = pollSignal('job-a')
    const infoCount = toast.info.mock.calls.length
    restore.resolve({ jobs: [{ job_id: 'job-old', key, title: 'Captured' }] }); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-old')).toBe(false)
    expect(signal.aborted).toBe(false)
    expect(toast.info).toHaveBeenCalledTimes(infoCount)
    current.resolve(finished('job-a')); await settle()
    expect(toast.error).toHaveBeenCalledWith('奖励任务：成功 1，失败 1，未完成 0')
  })

  it.each([
    ['xingchi-register-00000000', 'platform'], ['xingchi-login-00000000', 'platform'],
    ['xingchi-register-00000000', 'deactivate'], ['xingchi-login-00000000', 'deactivate'],
    ['xingchi-register-00000000', 'unmount'], ['xingchi-login-00000000', 'unmount'],
  ])('恢复 %s 在页面上下文 %s 后不再绑定', async (key, change) => {
    const pending = deferred<unknown>(); restoreReply = pending.promise
    const { store, router } = await mountPage()
    if (change === 'platform') store.setCurrent('qoder', '')
    else if (change === 'deactivate') await router.push('/other')
    else { wrapper!.unmount(); wrapper = null }
    await settle()
    pending.resolve({ jobs: [{ job_id: 'job-old', key }] }); await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-old')).toBe(false)
    expect(toast.info).not.toHaveBeenCalled()
  })

  it.each(['xingchi-register-00000000', 'xingchi-login-00000000'])('当前恢复 %s 仍可绑定，之后不被奖励解绑误停', async (key) => {
    restoreReply = { jobs: [{ job_id: 'job-old', key, title: 'Captured' }] }
    const { store } = await mountPage(); const signal = pollSignal('job-old')
    expect(signal.aborted).toBe(false)
    store.setCurrent('qoder', ''); await settle()
    expect(signal.aborted).toBe(false)
  })

  it.each([
    ['checkin-all', 'success'], ['checkin-all', 'failed'], ['checkin-all', 'reject'],
    ['redeem-all', 'success'], ['redeem-all', 'failed'], ['redeem-all', 'reject'],
  ])('旧 %s POST 在普通任务绑定后 %s 不覆盖或提示，pending 仍释放', async (action, outcome) => {
    const old = deferred<unknown>(); const current = deferred<unknown>()
    if (action === 'checkin-all') checkinReply = old.promise
    else redeemReply = old.promise
    const path = action === 'checkin-all' ? '/api/xingchi/checkin-all' : '/api/xingchi/redeem-all'
    const { view } = await mountPage(); await select(view, action); await settle()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === path)).toHaveLength(1)
    await select(view, 'refresh-all'); await settle()
    const signal = pollSignal('job-c')
    const reads = vi.mocked(accounts.listAccounts).mock.calls.length
    const infoCount = toast.info.mock.calls.length
    if (outcome === 'reject') old.reject(new Error('unavailable'))
    else old.resolve(outcome === 'failed' ? { ok: false } : { ok: true, job_id: 'job-stale', total: 2 })
    await settle()
    expect(vi.mocked(request.http).mock.calls.some((call) => call[1] === '/api/accounts/job/job-stale')).toBe(false)
    expect(signal.aborted).toBe(false)
    expect(toast.info).toHaveBeenCalledTimes(infoCount)
    expect(toast.success).not.toHaveBeenCalled(); expect(toast.error).not.toHaveBeenCalled()
    expect(accounts.listAccounts).toHaveBeenCalledTimes(reads)
    if (action === 'checkin-all') checkinReply = { ok: true, job_id: 'job-new', total: 2 }
    else redeemReply = { ok: true, job_id: 'job-new', total: 2 }
    polls.set('job-new', current.promise)
    await select(view, action); await settle()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === path)).toHaveLength(2)
    expect(pollSignal('job-new').aborted).toBe(false)
    current.resolve(finished('job-new', action === 'checkin-all' ? 'xingchi-checkin' : 'xingchi-redeem')); await settle()
    expect(toast.error).toHaveBeenCalledTimes(1)
    expect(toast.error).toHaveBeenCalledWith('奖励任务：成功 1，失败 1，未完成 0')
  })

  it('兑奖确认期间绑定新任务后不发送旧 POST，确认锁随后可重用', async () => {
    const pending = deferred<boolean>(); confirm.mockReturnValueOnce(pending.promise)
    const { view } = await mountPage(); await select(view, 'redeem-all'); await settle()
    await select(view, 'refresh-all'); await settle()
    pending.resolve(true); await settle()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/redeem-all')).toHaveLength(0)
    expect(pollSignal('job-c').aborted).toBe(false)
    await select(view, 'redeem-all'); await settle()
    expect(vi.mocked(request.http).mock.calls.filter((call) => call[1] === '/api/xingchi/redeem-all')).toHaveLength(1)
    expect(pollSignal('job-b').aborted).toBe(false)
  })
})
