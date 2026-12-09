import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import RewardLogDialog from '@/pages/accounts/RewardLogDialog.vue'
import * as api from '@/api/xingchi'
import { setLocale } from '@/i18n'

const suspended = ref(false)
vi.mock('@/composables', async (original) => ({
  ...await original<typeof import('@/composables')>(), useKeepAliveSuspended: () => suspended,
}))
vi.mock('@/api/xingchi', async (original) => ({ ...await original<typeof import('@/api/xingchi')>(), getRewardEvents: vi.fn() }))
const getRewardEvents = vi.mocked(api.getRewardEvents)
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>((done) => { resolve = done }); return { promise, resolve } }
let wrapper: VueWrapper | null = null
function mountLog() {
  wrapper = mount(RewardLogDialog, { props: { show: true, accountId: 1 }, global: { stubs: {
    Modal: { props: ['show'], template: '<section v-if="show"><slot /><slot name="footer" /></section>' },
    Btn: defineComponent({ emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' }),
    Empty: { props: ['description'], template: '<p class="empty">{{ description }}</p>' },
    ErrorBlock: defineComponent({ props: ['title'], emits: ['retry'], template: '<button class="retry" @click="$emit(\'retry\')">{{ title }}</button>' }),
  } } })
  return wrapper
}
beforeEach(async () => { vi.clearAllMocks(); suspended.value = false; await setLocale('zh-CN') })
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('奖励日志的目标与清理', () => {
  it('旧账号结果不能覆盖新账号，目标变化立即取消并清空', async () => {
    const first = deferred<api.XingchiRewardEventsPayload>()
    const second = deferred<api.XingchiRewardEventsPayload>()
    getRewardEvents.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const view = mountLog()
    const signal = getRewardEvents.mock.calls[0]![2]!
    await view.setProps({ accountId: 2 })
    expect(signal.aborted).toBe(true)
    second.resolve({ items: [{ id: 2, account_id: 2, action: 'box', status: 'ok', amount: 0 }] })
    await flushPromises()
    first.resolve({ items: [{ id: 1, account_id: 1, action: 'draw', status: 'ok', amount: 5 }] })
    await flushPromises()
    expect(view.findAll('.acc-reward-log__row')).toHaveLength(1)
    expect(view.find('.acc-reward-log__action').text()).toBe('宝箱')
    expect(view.find('.acc-reward-log__amount').text()).toBe('0')
  })
  it('空、失败、重试分别可见', async () => {
    getRewardEvents.mockRejectedValueOnce(new Error('unavailable'))
    const view = mountLog()
    await flushPromises()
    expect(view.find('.retry').exists()).toBe(true)
    getRewardEvents.mockResolvedValueOnce({ items: [] })
    await view.find('.retry').trigger('click'); await flushPromises()
    expect(view.find('.empty').text()).toBe('还没有奖励记录。')
  })
  it('关闭后旧请求失效，重开重新读取；KeepAlive 挂起与卸载取消', async () => {
    const pending = deferred<api.XingchiRewardEventsPayload>()
    getRewardEvents.mockReturnValueOnce(pending.promise)
    const view = mountLog()
    const firstSignal = getRewardEvents.mock.calls[0]![2]!
    await view.setProps({ show: false })
    expect(firstSignal.aborted).toBe(true)
    pending.resolve({ items: [{ id: 1, account_id: 1, action: 'checkin', status: 'ok', amount: 1 }] })
    await flushPromises()
    const reopened = deferred<api.XingchiRewardEventsPayload>()
    getRewardEvents.mockReturnValueOnce(reopened.promise)
    await view.setProps({ show: true })
    expect(view.findAll('.acc-reward-log__row')).toHaveLength(0)
    const secondSignal = getRewardEvents.mock.calls[1]![2]!
    suspended.value = true; await flushPromises()
    expect(secondSignal.aborted).toBe(true)
    const final = deferred<api.XingchiRewardEventsPayload>()
    getRewardEvents.mockReturnValueOnce(final.promise)
    suspended.value = false; await flushPromises()
    const thirdSignal = getRewardEvents.mock.calls[2]![2]!
    view.unmount(); wrapper = null
    expect(thirdSignal.aborted).toBe(true)
    reopened.resolve({ items: [] }); final.resolve({ items: [] }); await flushPromises()
  })
})
