import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent } from 'vue'
import { type AccountJobSnapshot, jobDoneText } from '@/api/accounts'
import { toXingchiRewardJobItem, toXingchiRewardJobSnapshot } from '@/api/xingchi-reward-job'
import JobProgress from '@/components/overlay/JobProgress.vue'
import JobDetailDrawer from '@/pages/accounts/JobDetailDrawer.vue'
import { setLocale } from '@/i18n'

const privateText = 'fixture-private-value <script>rejected</script>'
let wrappers: VueWrapper[] = []
beforeEach(async () => { await setLocale('zh-CN'); vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} }) })
afterEach(() => { wrappers.forEach(wrapper => wrapper.unmount()); wrappers = []; document.body.innerHTML = ''; vi.unstubAllGlobals() })

function renderJob(snapshot: AccountJobSnapshot) {
  const safe = toXingchiRewardJobSnapshot(snapshot)
  const progress = mount(JobProgress, { props: { jobs: [toXingchiRewardJobItem(snapshot)] }, attachTo: document.body })
  const detail = mount(JobDetailDrawer, { props: { show: true, snapshot: safe }, attachTo: document.body,
    global: { stubs: { FormDrawer: defineComponent({ template: '<section><slot /></section>' }) } } })
  wrappers.push(progress, detail)
  return { safe, progress, detail }
}

describe('reward job diagnostics survive the display adapter', () => {
  it('shows local reasons in the real progress message and detail rows', () => {
    const { progress, detail, safe } = renderJob({ job_id: 'fixture-job', key: 'xingchi-redeem', status: 'finished',
      total: 2, done: 2, percent: 100,
      items: [{ id: 1, state: 'error', checkin: 'need_login', reason_code: 'need_login', email: privateText, error: privateText },
        { id: 2, state: 'ok', checkin: 'skipped', reason_code: 'busy', email: privateText, summary: privateText }],
      result: { ok: 1, total: 2, reason_code: 'need_login', summary: privateText } })
    expect(progress.get('.mh-jobs__msg').text()).toContain('请重新登录')
    expect(detail.text()).toContain('奖励服务繁忙')
    expect(detail.findAll('.acc-job__name').map(row => row.text())).toEqual(['#1', '#2'])
    expect(JSON.stringify(safe)).not.toContain('fixture-private-value')
    expect(document.body.innerHTML).not.toContain('fixture-private-value')
  })

  it('preserves an explicit false failure even when the producer completed with zero rows', () => {
    const { safe, progress } = renderJob({ job_id: 'fixture-job', key: 'xingchi-checkin', status: 'finished',
      total: 0, done: 0, percent: 0, items: [], result: { ok: false, total: 0, reason_code: 'account_unavailable' } })
    expect(safe.status).toBe('failed')
    expect(safe.result?.ok).toBe(false)
    expect(jobDoneText(safe)).toContain('奖励任务失败')
    expect(progress.get('.mh-jobs__msg').text()).toContain('目标账号不可用')
    expect(progress.text()).not.toContain('已完成')
  })

  it('unknown job reason codes and arbitrary exception fields stay outside the DOM', () => {
    const { safe } = renderJob({ job_id: 'fixture-job', key: 'xingchi-redeem', status: 'failed',
      total: 1, done: 1, items: [{ id: 1, state: 'error', reason_code: privateText, error: privateText }],
      error: privateText, current: privateText, result: { ok: false, reason_code: privateText, error: privateText } })
    expect(JSON.stringify(safe)).not.toContain('fixture-private-value')
    expect(document.body.innerHTML).not.toContain('fixture-private-value')
    expect(document.body.textContent).toContain('奖励任务失败')
  })
})

// A producer test writes real /api/accounts/job/{id} JSON in an isolated run.
// Supplying that explicit fixture connects the Python job producer to these consumers.
interface FixtureFileSystem {
  readFileSync(path: string, encoding: 'utf8'): string
}
declare const process: {
  env: { MIRAIHUB_REWARD_JOB_FIXTURES?: string }
}
const { readFileSync } = await vi.importActual<FixtureFileSystem>('node:fs')
const fixturePath = process.env.MIRAIHUB_REWARD_JOB_FIXTURES
const fixtures: Array<{ case: string; snapshot: AccountJobSnapshot }> = fixturePath
  ? JSON.parse(readFileSync(fixturePath, 'utf8')).snapshots : []
describe.skipIf(!fixturePath)('isolated real reward job HTTP snapshots to rendered consumers', () => {
  it('contains the complete expected producer scenarios', () => {
    expect(fixtures.map(item => item.case).sort()).toEqual(['account_list_failed', 'need_login_and_busy', 'worker_failed'])
  })
  it.each(fixtures)('renders the real $case snapshot safely', ({ case: caseName, snapshot }) => {
    const { safe, progress, detail } = renderJob(snapshot)
    if (caseName === 'need_login_and_busy') {
      expect(progress.get('.mh-jobs__msg').text()).toContain('请重新登录')
      expect(detail.text()).toContain('奖励服务繁忙')
    } else {
      expect(safe.status).toBe('failed')
      expect(safe.result?.ok).toBe(false)
      expect(progress.get('.mh-jobs__msg').text()).toContain('奖励任务失败')
      expect(progress.get('.mh-jobs__msg').text()).toContain(caseName === 'account_list_failed' ? '目标账号不可用' : '奖励服务未能完成请求')
    }
    for (const forbidden of ['email', 'uid', 'last_error', 'fixture-private', 'access_token', 'refresh_token']) {
      expect(JSON.stringify(safe)).not.toContain(forbidden)
      expect(document.body.innerHTML).not.toContain(forbidden)
    }
  })
})
