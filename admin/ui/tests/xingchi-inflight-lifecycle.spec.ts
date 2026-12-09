import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { KeepAlive, defineComponent, h, nextTick, ref } from 'vue'
import { ApiError } from '@/api/http'
import { observeXingchiInflight, type InflightEvent, type InflightSnapshot } from '@/api/xingchi-inflight'
import { useXingchiInflight } from '@/composables/useXingchiInflight'

vi.mock('@/api/xingchi-inflight', async (original) => ({ ...await original<typeof import('@/api/xingchi-inflight')>(), observeXingchiInflight: vi.fn() }))
interface Connection { receive: (event: InflightEvent) => void; signal: AbortSignal; resolve: () => void; reject: (error: unknown) => void }
const connections: Connection[] = []
const enabled = ref(true), scope = ref('xingchi'), visible = ref(true)
let snapshot: InflightSnapshot | null = null
let wrapper: VueWrapper | null = null
const packet = (revision: number, count = 1): InflightEvent => ({ event: 'inflight', snapshot: { revision, counts: { '1': count } } })
async function settle() { for (let i = 0; i < 5; i += 1) await Promise.resolve(); await nextTick() }
function mountState() {
  const Child = defineComponent({ setup() { useXingchiInflight(enabled, () => scope.value, (value) => { snapshot = value }); return () => null } })
  wrapper = mount(defineComponent({ setup: () => () => h(KeepAlive, null, { default: () => visible.value ? h(Child) : null }) }))
}
beforeEach(() => {
  vi.useFakeTimers(); vi.clearAllMocks(); connections.length = 0
  enabled.value = true; scope.value = 'xingchi'; visible.value = true; snapshot = null
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
  vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true)
  vi.mocked(observeXingchiInflight).mockImplementation((receive, signal) => new Promise<void>((resolve, reject) => { connections.push({ receive, signal, resolve, reject }) }))
})
afterEach(() => { wrapper?.unmount(); wrapper = null; vi.restoreAllMocks(); vi.useRealTimers() })

describe('集中在途流生命周期', () => {
  it('仅一条连接，同流拒绝旧revision，新流接受回落revision并挡旧reader', async () => {
    mountState(); expect(connections).toHaveLength(1)
    const old = connections[0]!
    old.receive(packet(100, 2)); old.receive(packet(99, 9)); expect(snapshot?.counts['1']).toBe(2)
    old.resolve(); await settle(); expect(snapshot).toBeNull()
    vi.advanceTimersByTime(1000); expect(connections).toHaveLength(2)
    connections[1]!.receive(packet(0, 1)); old.receive(packet(101, 9)); await settle()
    expect(snapshot).toEqual({ revision: 0, counts: { '1': 1 } })
  })
  it('切平台同步abort/clear；同平台换selector也生成新连接', async () => {
    mountState(); const old = connections[0]!
    old.receive(packet(1)); enabled.value = false
    expect(old.signal.aborted).toBe(true); expect(snapshot).toBeNull()
    old.receive(packet(2, 9)); expect(snapshot).toBeNull()
    enabled.value = true; expect(connections).toHaveLength(2)
    const second = connections[1]!
    scope.value = 'xingchi:scope'; expect(second.signal.aborted).toBe(true)
    expect(connections).toHaveLength(3)
  })
  it('reauth立即结束旧reader，250ms后新连接，不依赖旧promise结束', async () => {
    mountState(); const old = connections[0]!
    old.receive(packet(5)); old.receive({ event: 'reauth' })
    expect(old.signal.aborted).toBe(true); expect(snapshot).toBeNull()
    vi.advanceTimersByTime(249); expect(connections).toHaveLength(1)
    vi.advanceTimersByTime(1); expect(connections).toHaveLength(2)
    connections[1]!.receive(packet(0)); old.resolve(); old.receive(packet(9, 9)); await settle()
    expect(snapshot?.revision).toBe(0); expect(connections).toHaveLength(2)
  })
  it('unavailable使用backoff；无有效快照持续失败最多30秒', async () => {
    mountState(); const delays = [1000, 2000, 4000, 8000, 16000, 30000, 30000]
    for (const delay of delays) {
      const before = connections.length
      connections.at(-1)!.receive({ event: 'unavailable' })
      vi.advanceTimersByTime(delay - 1); expect(connections).toHaveLength(before)
      vi.advanceTimersByTime(1); expect(connections).toHaveLength(before + 1)
    }
    connections.at(-1)!.receive(packet(0)); connections.at(-1)!.resolve(); await settle()
    const before = connections.length; vi.advanceTimersByTime(1000); expect(connections).toHaveLength(before + 1)
  })
  it('draining按30s有界重试，重启后自愈', async () => {
    mountState(); const old = connections[0]!
    old.receive(packet(2)); old.receive({ event: 'draining' }); old.receive(packet(3, 8))
    old.resolve(); await settle()
    expect(snapshot).toBeNull(); expect(connections).toHaveLength(1)
    vi.advanceTimersByTime(29_999); expect(connections).toHaveLength(1)
    vi.advanceTimersByTime(1); expect(connections).toHaveLength(2)
    connections[1]!.receive(packet(0)); await settle()
    expect(snapshot?.revision).toBe(0)
  })
  it.each([401, 403])('HTTP%s停止重试，旧结果不写入', async (status) => {
    mountState(); connections[0]!.reject(new ApiError(status, ''))
    await settle(); vi.advanceTimersByTime(60_000)
    expect(connections).toHaveLength(1); expect(snapshot).toBeNull()
  })
  it('离线/隐藏终止，online/前台恢复，卸载移除监听和retry', async () => {
    mountState(); const old = connections[0]!
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    window.dispatchEvent(new Event('offline')); expect(old.signal.aborted).toBe(true)
    vi.advanceTimersByTime(60_000); expect(connections).toHaveLength(1)
    vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(true)
    window.dispatchEvent(new Event('online')); expect(connections).toHaveLength(2)
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange')); expect(connections[1]!.signal.aborted).toBe(true)
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange')); expect(connections).toHaveLength(3)
    wrapper!.unmount(); wrapper = null
    expect(connections[2]!.signal.aborted).toBe(true)
    window.dispatchEvent(new Event('online')); document.dispatchEvent(new Event('visibilitychange'))
    await settle(); vi.advanceTimersByTime(60_000); expect(connections).toHaveLength(3)
  })
  it('KeepAlive离开abort且清空，回到页面重连，卸载清理待重试', async () => {
    mountState(); connections[0]!.receive(packet(3)); visible.value = false; await nextTick()
    expect(connections[0]!.signal.aborted).toBe(true); expect(snapshot).toBeNull()
    visible.value = true; await nextTick(); expect(connections).toHaveLength(2)
    connections[1]!.resolve(); await settle(); expect(vi.getTimerCount()).toBe(1)
    wrapper!.unmount(); wrapper = null; expect(vi.getTimerCount()).toBe(0)
  })
  it('未启用时零连接，挂载实例各自清理不共享取消器', () => {
    enabled.value = false; mountState(); expect(connections).toHaveLength(0)
    enabled.value = true; expect(connections).toHaveLength(1)
    wrapper!.unmount(); wrapper = null; expect(connections[0]!.signal.aborted).toBe(true)
    mountState(); expect(connections).toHaveLength(2); expect(connections[1]!.signal.aborted).toBe(false)
  })
  it('两个独立挂载实例的abort互不影响', async () => {
    const firstVisible = ref(true)
    const Child = defineComponent({ setup() { useXingchiInflight(enabled, () => scope.value, () => undefined); return () => null } })
    wrapper = mount(defineComponent({ setup: () => () => h('div', [firstVisible.value ? h(Child, { key: 1 }) : null, h(Child, { key: 2 })]) }))
    expect(connections).toHaveLength(2)
    firstVisible.value = false; await nextTick()
    expect(connections[0]!.signal.aborted).toBe(true)
    expect(connections[1]!.signal.aborted).toBe(false)
    wrapper.unmount(); wrapper = null; expect(connections[1]!.signal.aborted).toBe(true)
  })
})
