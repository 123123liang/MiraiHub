import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { KeepAlive, defineComponent, h, nextTick, ref } from 'vue'
import { useXingchiRewards } from '@/composables/useXingchiRewards'
import * as api from '@/api/xingchi'
import { t } from '@/i18n'

vi.mock('@/api/xingchi', async (original) => ({ ...await original<typeof import('@/api/xingchi')>(), getRewardStatus: vi.fn() }))
const getRewardStatus = vi.mocked(api.getRewardStatus)
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>((done) => { resolve = done }); return { promise, resolve } }
let wrapper: VueWrapper | null = null
let state!: ReturnType<typeof useXingchiRewards>
const enabled = ref(true)
const scope = ref('xingchi')
const visible = ref(true)
function mountState() {
  const Child = defineComponent({ setup() { state = useXingchiRewards(enabled, scope, t); return () => null } })
  wrapper = mount(defineComponent({ setup: () => () => h(KeepAlive, null, { default: () => visible.value ? h(Child) : null }) }))
}
beforeEach(() => { vi.clearAllMocks(); enabled.value = true; scope.value = 'xingchi'; visible.value = true })
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('独立奖励读取生命周期', () => {
  it('未结束的请求可取消，切作用域立即清空并抑制旧响应', async () => {
    const pending = deferred<api.XingchiRewardStatusPayload>()
    getRewardStatus.mockReturnValueOnce(pending.promise)
    mountState()
    const work = state.load()
    const signal = getRewardStatus.mock.calls[0]![1]!
    expect(state.loading.value).toBe(true)
    scope.value = 'qoder'
    enabled.value = false
    expect(signal.aborted).toBe(true)
    expect(state.items.value).toEqual([])
    pending.resolve({ items: [{ account_id: 1, tickets_available: 2 }] })
    await work
    expect(state.items.value).toEqual([])
  })
  it('失败保留历史读数并显式标旧，重试成功解除失败和标旧', async () => {
    getRewardStatus.mockResolvedValueOnce({ items: [{ account_id: 1, tickets_available: 0 }] })
    mountState()
    await state.load()
    getRewardStatus.mockRejectedValueOnce(new Error('unavailable'))
    await state.load()
    expect(state.failed.value).toBe(true)
    expect(state.cells.value.get(1)?.tickets).toBe(0)
    expect(state.cells.value.get(1)?.stale).toBe(true)
    getRewardStatus.mockResolvedValueOnce({ items: [{ account_id: 1, tickets_available: null }] })
    await state.load()
    expect(state.failed.value).toBe(false)
    expect(state.stale.value).toBe(false)
    expect(state.cells.value.get(1)?.tickets).toBeNull()
  })
  it('KeepAlive 离开取消在途，恢复后新读取不被旧结果覆盖', async () => {
    const old = deferred<api.XingchiRewardStatusPayload>()
    getRewardStatus.mockReturnValueOnce(old.promise)
    mountState()
    const first = state.load()
    const signal = getRewardStatus.mock.calls[0]![1]!
    visible.value = false
    await nextTick()
    expect(signal.aborted).toBe(true)
    visible.value = true
    await nextTick()
    getRewardStatus.mockResolvedValueOnce({ items: [{ account_id: 1, tickets_available: 0 }] })
    await state.load()
    old.resolve({ items: [{ account_id: 1, tickets_available: 9 }] })
    await first
    expect(state.cells.value.get(1)?.tickets).toBe(0)
  })
  it('卸载取消请求，未启用的平台不读取奖励', async () => {
    const pending = deferred<api.XingchiRewardStatusPayload>()
    getRewardStatus.mockReturnValueOnce(pending.promise)
    mountState()
    const work = state.load()
    const signal = getRewardStatus.mock.calls[0]![1]!
    wrapper!.unmount(); wrapper = null
    expect(signal.aborted).toBe(true)
    pending.resolve({ items: [] }); await work
    enabled.value = false
    mountState()
    await state.load(); await flushPromises()
    expect(getRewardStatus).toHaveBeenCalledTimes(1)
  })
})
