import { beforeEach, describe, expect, it, vi } from 'vitest'
import { http } from '@/api/http'
import { setLocale } from '@/i18n'
import { getRewardEvents, getRewardStatus, jobSnapshotFrom, redeemAccount, rewardCount, startCheckinAll,
  startRedeemAll, toRewardCell, toRewardCells, toRewardEventViews } from '@/api/xingchi'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
beforeEach(async () => { vi.clearAllMocks(); await setLocale('zh-CN') })

describe('奖励读数与安全投影', () => {
  it.each([undefined, null, NaN, Infinity, -1, 0.5, false, '0', ''])('保留未知或不合法计数 %s', (value) => {
    expect(rewardCount(value)).toBeNull()
  })
  it('确认零、正值与缺失字段分别展示', () => {
    const cell = toRewardCell({ account_id: 1, claimed_today: false, tickets_available: 0, boxes_available: null })
    expect(cell.tickets).toBe(0)
    expect(cell.ticketsText).toContain('0')
    expect(cell.boxes).toBeNull()
    expect(cell.boxesText).toContain('—')
    expect(toRewardCell({ account_id: 1, tickets_available: 2 }).tickets).toBe(2)
    expect(toRewardCell(null).state).toBe('unknown')
  })
  it('已签到优先于最近错误；未知 claimed 不被误写为未签', () => {
    const cell = toRewardCell({ account_id: 1, claimed_today: true, checkin_amount: 0, last_error: 'unavailable' }, undefined, true)
    expect(cell.state).toBe('ok')
    expect(cell.title).not.toContain('unavailable')
    expect(cell.stale).toBe(true)
    expect(toRewardCell({ account_id: 1, claimed_today: null }).state).toBe('unknown')
    expect(toRewardCell({ account_id: 1, claimed_today: false, last_error: 'unavailable' }).state).toBe('failed')
  })
  it('状态映射仅按有效目标 ID 建表', () => {
    const cells = toRewardCells([{ account_id: 0 }, { account_id: 1, tickets_available: 0 }])
    expect([...cells.keys()]).toEqual([1])
  })
  it('日志仅显示白名单动作和状态，未知内容不透传；金额零和未知不同', () => {
    const rows = toRewardEventViews([
      { id: 1, account_id: 1, action: 'checkin', status: 'ok', amount: 0 },
      { id: 2, account_id: 1, action: '__proto__', status: 'unavailable', amount: null, day: 'invalid' },
    ])
    expect(rows[0]!.amountText).toBe('0')
    expect(rows[1]!.amountText).toBe('—')
    expect(rows[1]!.actionLabel).toBe('—')
    expect(rows[1]!.statusLabel).toBe('—')
    expect(rows[1]!.day).toBe('')
  })
  it('失败或缺 ID 的回执不伪造 job', () => {
    expect(jobSnapshotFrom({ ok: false, job_id: 'job-1' }, '')).toBeNull()
    expect(jobSnapshotFrom({ ok: true }, '')).toBeNull()
    expect(jobSnapshotFrom({ ok: true, job_id: 'job-1', total: 0 }, '')?.total).toBe(0)
  })
})

describe('现有奖励 API 合同', () => {
  it('状态与日志传递目标、有限条数及同一个取消信号', async () => {
    const controller = new AbortController()
    vi.mocked(http).mockResolvedValue({ items: [] })
    await getRewardStatus({ accountId: 1 }, controller.signal)
    expect(http).toHaveBeenLastCalledWith('GET', '/api/xingchi/reward-status', { query: { account_id: 1 }, signal: controller.signal })
    await getRewardEvents(1, 999, controller.signal)
    expect(http).toHaveBeenLastCalledWith('GET', '/api/xingchi/reward-events', { query: { account_id: 1, limit: 500 }, signal: controller.signal })
  })
  it('批量/单号动作复用现有端点，只发送声明的开关', async () => {
    vi.mocked(http).mockResolvedValue({ ok: true, job_id: 'job-1' })
    await startCheckinAll()
    expect(http).toHaveBeenLastCalledWith('POST', '/api/xingchi/checkin-all')
    await startRedeemAll({ draw: true, box: false })
    expect(http).toHaveBeenLastCalledWith('POST', '/api/xingchi/redeem-all', { body: { draw: true, box: false } })
    await redeemAccount(1)
    expect(http).toHaveBeenLastCalledWith('POST', '/api/xingchi/redeem/1')
  })
})
