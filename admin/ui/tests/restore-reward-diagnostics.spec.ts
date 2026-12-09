import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, onMounted, provide, ref } from 'vue'
import { createPinia } from 'pinia'
import { NConfigProvider, NDialogProvider } from 'naive-ui'
import AccountsTable from '@/pages/accounts/AccountsTable.vue'
import DynamicIsland from '@/components/feedback/DynamicIsland.vue'
import { createIslandQueue, islandKey, type IslandQueue } from '@/components/feedback/islandQueue'
import { useAccountActions } from '@/pages/accounts/useAccountActions'
import { toAccountRows, type AccountItem, type AccountRow } from '@/api/accounts'
import { getRewardStatus, normalizeRewardItems, rewardReasonText, toRewardCells, type RewardCellView, type XingchiRewardStatusItem } from '@/api/xingchi'
import { http } from '@/api/http'
import { setLocale } from '@/i18n'

vi.mock('@/api/http', async original => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
const privateText = 'fixture-private-value <script>rejected</script>'
let wrapper: VueWrapper | null = null
let queue: IslandQueue
let statusReply: unknown
let redeemReply: unknown

async function settle() { await flushPromises(); await new Promise(resolve => setTimeout(resolve, 0)); await flushPromises() }
async function mountRewardTable() {
  queue = createIslandQueue()
  const Body = defineComponent({ setup() {
    const rows = ref(toAccountRows([{ id: 1, platform: 'xingchi', name: '', uid: '', status: 'active',
      balance_total: 0, balance_remain: 0, model_limits: [],
      last_sync_at: null, last_used_at: null, created_at: null,
      gateway_state: 'ready', gateway_until: null, gateway_reason: '',
      credits_expiring_soon: 0, credits_evergreen: 0, credits_expired: 0, credits_soonest_expire_at: null,
      token_supported: false, token_expires_at: null, token_state: '',
      renewal_expires_at: null, renewal_state: '' } satisfies AccountItem]))
    const cells = ref(new Map<number, RewardCellView>())
    const actions = useAccountActions({ rows, load: async () => {}, startJob: () => {}, onDeleted: () => {},
      storagePlatform: () => 'xingchi', scope: () => 'xingchi' })
    onMounted(async () => { cells.value = toRewardCells(normalizeRewardItems<XingchiRewardStatusItem>(await getRewardStatus())) })
    return () => h(AccountsTable, { rows: rows.value, total: 1, page: 1, pageSize: 20, sortBy: '', sortOrder: '',
      showReward: true, rewardCells: cells.value, onAction: (row: AccountRow, key: string) => { void actions.runRowAction(row, key) } })
  } })
  const Provider = defineComponent({ setup() { provide(islandKey, queue); return () => [h(Body), h(DynamicIsland, { queue })] } })
  const Host = defineComponent({ setup() { return () => h(NConfigProvider, null, {
    default: () => h(NDialogProvider, null, { default: () => h(Provider) }),
  }) } })
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [createPinia()] } })
  await settle()
  return wrapper
}

beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN')
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  statusReply = { items: [{ account_id: 1, claimed_today: false, has_error: true, last_reason_code: 'need_login',
    last_error: privateText, email: privateText, tickets_available: 0, boxes_available: null }] }
  redeemReply = { ok: false, drawn: 0, boxes: 0, reason_code: 'busy', reason: privateText, errors: [privateText],
    error: privateText, email: privateText, summary: privateText }
  vi.mocked(http).mockImplementation((async (_method: string, path: string) => {
    if (path === '/api/xingchi/reward-status') return statusReply
    if (path === '/api/xingchi/redeem/1') { if (redeemReply instanceof Error) throw redeemReply; return redeemReply }
    throw new Error('unexpected request')
  }) as never)
})
afterEach(() => { wrapper?.unmount(); wrapper = null; queue?.dispose(); document.body.innerHTML = ''; vi.unstubAllGlobals() })

describe('safe reward diagnostics reach the rendered account UI', () => {
  it('uses the real status API and table tooltip while discarding arbitrary text', async () => {
    const view = await mountRewardTable()
    const tooltip = view.get('.acc-reward').attributes('title')
    expect(tooltip).toContain('登录凭据不可用，请重新登录')
    expect(tooltip).toContain('转盘 0')
    expect(tooltip).toContain('宝箱 —')
    expect(view.html()).not.toContain(privateText)
    expect(view.html()).not.toContain('<script>')
    expect(http).toHaveBeenCalledWith('GET', '/api/xingchi/reward-status', { query: undefined, signal: undefined })
  })

  it('unknown codes and legacy text retain a generic failure without exposing their contents', async () => {
    statusReply = { items: [{ account_id: 1, claimed_today: false, has_error: true, last_reason_code: privateText, last_error: privateText }] }
    const view = await mountRewardTable()
    expect(view.get('.acc-reward').attributes('title')).toContain('最近一次奖励检查失败')
    expect(view.html()).not.toContain('fixture-private-value')
    expect(rewardReasonText('__proto__')).toBe('')
  })

  it.each([['busy', '奖励服务繁忙'], ['need_login', '请重新登录'], ['budget_exceeded', '本轮执行时间已到']])
  ('renders the safe %s reason in a real redemption toast', async (code, expected) => {
    redeemReply = { ...(redeemReply as object), reason_code: code }
    const view = await mountRewardTable()
    const table = view.getComponent(AccountsTable)
    table.vm.$emit('action', table.props('rows')[0]!, 'redeem'); await settle()
    expect(queue.history.value[0]?.tone).toBe('error')
    expect(queue.history.value[0]?.text).toContain(expected)
    expect(document.body.textContent).toContain(expected)
    expect(document.body.innerHTML).not.toContain('fixture-private-value')
    expect(http).toHaveBeenCalledWith('POST', '/api/xingchi/redeem/1')
  })

  it('shows a confirmed no-ticket result without claiming an unknown or failed request succeeded', async () => {
    redeemReply = { ok: true, drawn: 0, boxes: 0, reason_code: 'no_ticket' }
    const view = await mountRewardTable()
    const table = view.getComponent(AccountsTable)
    table.vm.$emit('action', table.props('rows')[0]!, 'redeem'); await settle()
    expect(queue.history.value[0]?.tone).toBe('info')
    expect(document.body.textContent).toContain('当前没有可用转盘券')
  })

  it.each([new Error(privateText), { ok: false, reason_code: privateText, error: privateText }])
  ('does not display arbitrary redemption errors', async reply => {
    redeemReply = reply
    const view = await mountRewardTable()
    const table = view.getComponent(AccountsTable)
    table.vm.$emit('action', table.props('rows')[0]!, 'redeem'); await settle()
    expect(queue.history.value[0]?.tone).toBe('error')
    expect(document.body.textContent).toContain('兑奖未完成')
    expect(document.body.innerHTML).not.toContain('fixture-private-value')
  })

  it('uses a local English diagnostic when the locale changes', async () => {
    await setLocale('en-US')
    const view = await mountRewardTable()
    expect(view.get('.acc-reward').attributes('title')).toContain('Login credentials are unavailable. Sign in again.')
    expect(rewardReasonText('credential_persist_failed')).toContain('could not be saved')
  })
})
