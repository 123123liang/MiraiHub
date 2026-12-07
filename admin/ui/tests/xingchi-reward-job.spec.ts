import { beforeEach, describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { jobDoneText, toJobItem, type AccountJobSnapshot } from '@/api/accounts'
import { rewardAmount, rewardCount, toRewardCell, toRewardEventViews } from '@/api/xingchi-rewards'
import { isXingchiRewardJob, toXingchiRewardJobItem, toXingchiRewardJobSnapshot } from '@/api/xingchi-reward-job'
import JobDetailDrawer from '@/pages/accounts/JobDetailDrawer.vue'
import { setLocale } from '@/i18n'

beforeEach(async () => { await setLocale('zh-CN') })
function produced(overrides: Partial<AccountJobSnapshot> = {}): AccountJobSnapshot {
  return { job_id: 'job-a', key: 'xingchi-checkin', status: 'finished', total: 2, done: 2, percent: 100,
    items: [
      { id: 41, email: 'discarded', state: 'ok', checkin: 'ok', amount: 4, drawn: 0, boxes: 0, balance: 10, error: '' },
      { id: 42, email: 'discarded', state: 'error', checkin: 'failed', amount: 0, drawn: 1, boxes: 2, balance: null, error: 'discarded' },
    ], result: { ok: 1, total: 2, drawn: 1, boxes: 2, results: [{ error: 'discarded' }] }, ...overrides }
}

describe('奖励生产者专用任务投影', () => {
  it('真实 id/state 明细和成功数量转为现有 UI 合同', () => {
    const safe = toXingchiRewardJobSnapshot(produced())
    expect(safe.items?.map((row) => [row.account_id, row.ok])).toEqual([[41, true], [42, false]])
    expect(safe.items?.[1]?.summary).toBe('失败 · 签到 失败 · 金额 0 · 转盘 1 次 · 宝箱 2 个 · 余额 —')
    expect(safe.status).toBe('failed')
    expect(toXingchiRewardJobItem(produced())).toMatchObject({ succeeded: 1, failed: 1, status: 'failed' })
    expect(jobDoneText(safe)).toBe('奖励任务：成功 1，失败 1，未完成 0')
    expect(JSON.stringify(safe)).not.toContain('discarded')
    expect(safe).not.toHaveProperty('current')
  })

  it('确认零成功不被 done 兜底转为成功；预算未完成数量不算失败', () => {
    const zero = produced({ items: [{ id: 42, state: 'error' }], done: 1, result: { ok: 0, total: 2 } })
    expect(toXingchiRewardJobItem(zero)).toMatchObject({ succeeded: 0, failed: 1 })
    expect(jobDoneText(toXingchiRewardJobSnapshot(zero))).toBe('奖励任务：成功 0，失败 1，未完成 1')
    const partial = produced({ total: 5, done: 2, result: { ok: 1, total: 5, deferred: [43], in_progress: [44, 45] } })
    expect(toXingchiRewardJobItem(partial)).toMatchObject({ succeeded: 1, failed: 1 })
    expect(jobDoneText(toXingchiRewardJobSnapshot(partial))).toContain('未完成 3')
  })

  it('明细截断时用真实完成数减汇总成功数，而非总账号数', () => {
    const value = produced({ total: 1000, done: 800, items_total: 800, items_truncated: true,
      items: [{ id: 800, state: 'ok' }], result: { ok: 790, total: 1000 } })
    expect(toXingchiRewardJobItem(value)).toMatchObject({ succeeded: 790, failed: 10 })
    expect(jobDoneText(toXingchiRewardJobSnapshot(value))).toContain('未完成 200')
    const running = produced({ status: 'running', done: 800, items_truncated: true,
      items: [{ id: 800, state: 'error' }], result: null })
    expect(toXingchiRewardJobItem(running)).toMatchObject({ succeeded: undefined, failed: undefined, status: 'running' })
    expect(toXingchiRewardJobItem(running).message).toContain('当前明细成功 0，失败 1')
  })

  it('任务级失败、未知状态和其它原始文本只产生固定安全文案', () => {
    const raw = produced({ status: 'failed', title: 'discarded', current: 'discarded', error: 'discarded',
      items: [{ id: 41, email: 'discarded', state: 'discarded', checkin: '__proto__', amount: 'discarded', error: 'discarded', summary: 'discarded' }],
      result: { ok: false, error: 'discarded', summary: 'discarded' } })
    const safe = toXingchiRewardJobSnapshot(raw)
    expect(jobDoneText(safe)).toBe('奖励任务失败')
    expect(safe.items?.[0]).toMatchObject({ account_id: 41, ok: false })
    expect(JSON.stringify(safe)).not.toContain('discarded')
    expect(JSON.stringify(safe)).not.toContain('__proto__')
    expect(isXingchiRewardJob({ key: 'xingchi-checkin' })).toBe(true)
    expect(isXingchiRewardJob({ key: 'xingchi-redeem' })).toBe(true)
    expect(isXingchiRewardJob({ key: 'xingchi-register' })).toBe(false)
  })

  it('现有详情抽屉用目标 ID 和失败样式显示投影明细', () => {
    const wrapper = mount(JobDetailDrawer, { props: { show: true, snapshot: toXingchiRewardJobSnapshot(produced()) },
      global: { stubs: { FormDrawer: defineComponent({ template: '<section><slot /></section>' }) } } })
    expect(wrapper.findAll('.acc-job__name').map((row) => row.text())).toEqual(['#41', '#42'])
    expect(wrapper.findAll('.is-failed')).toHaveLength(1)
    expect(wrapper.text()).toContain('转盘 1 次 · 宝箱 2 个')
    expect(wrapper.text()).not.toContain('discarded')
    wrapper.unmount()
  })

  it('其它任务仍使用原通用字段和摘要', () => {
    const ordinary = produced({ key: 'refresh', items: [{ account_id: 41, ok: false, reason: 'failed' }],
      result: { refreshed: 1, failed: 1, summary: 'complete' } })
    expect(isXingchiRewardJob(ordinary)).toBe(false)
    expect(toJobItem(ordinary)).toMatchObject({ succeeded: 1, failed: 1, message: 'complete' })
    expect(jobDoneText(ordinary)).toBe('complete')
  })
})

describe('奖励金额与离散计数边界', () => {
  it('金额采用独立有限非负值合同，次数仍要求安全整数', () => {
    expect(rewardAmount(0)).toBe(0)
    expect(rewardAmount(0.5)).toBe(0.5)
    expect(rewardCount(0.5)).toBeNull()
    for (const value of [undefined, null, NaN, Infinity, -1, false, '0']) expect(rewardAmount(value)).toBeNull()
    expect(toRewardCell({ account_id: 41, claimed_today: true, checkin_amount: 4, tickets_available: 0 }).checkinText).toBe('✓ +4')
    expect(toRewardEventViews([{ id: 1, account_id: 41, action: 'checkin', status: 'ok', amount: 0 }])[0]?.amountText).toBe('0')
  })
})
