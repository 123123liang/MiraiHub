import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, KeepAlive, nextTick, ref } from 'vue'
import { ApiError, http } from '@/api/http'
import { useXingchiConcurrency } from '@/composables/useXingchiConcurrency'
import { setLocale, t } from '@/i18n'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
const toast = { success: vi.fn(), warning: vi.fn(), error: vi.fn() }
let wrapper: VueWrapper | null = null
let settings!: ReturnType<typeof useXingchiConcurrency>
const enabled = ref(true), scope = ref('xingchi'), shown = ref(true)
const current = { configured: { base_inflight: 4, account_inflight: 10 },
  persisted: { base_inflight: 4, account_inflight: 10 }, base_effective: 4, account_effective: 10,
  max_inflight: 10, overrides: [{ id: 1, max_in_flight: 3 }] }
const reply = { ok: true, ...current, applied_to_all: false, cleared_overrides: 0 }

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
async function settle() { await flushPromises(); await nextTick() }
function mountSettings() {
  const Child = defineComponent({ setup() { settings = useXingchiConcurrency(enabled, scope, t, toast); return () => null } })
  const Host = defineComponent({ components: { Child, KeepAlive }, setup: () => ({ shown }),
    template: '<KeepAlive><Child v-if="shown" /></KeepAlive>' })
  wrapper = mount(Host)
}
function puts() { return vi.mocked(http).mock.calls.filter((call) => call[0] === 'PUT') }

beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN'); enabled.value = true; scope.value = 'xingchi'; shown.value = true
  vi.spyOn(window, 'prompt').mockReturnValue('4')
  vi.mocked(http).mockImplementation((async (method: string) => method === 'GET' ? current : reply) as never)
})
afterEach(() => { wrapper?.unmount(); wrapper = null; vi.restoreAllMocks() })

describe('并发设置保存与回执', () => {
  it('已有单号覆盖时软动作只发 base，显示配置与实际有效值', async () => {
    vi.mocked(http).mockImplementation((async (method: string) => method === 'GET' ? current : { ...reply, base_effective: 2,
      base_env_override: true, env: { base_inflight: { present: true, valid: true, value: 2 } } }) as never)
    mountSettings(); await settings.edit('base_inflight')
    expect(puts()[0]?.[2]).toMatchObject({ body: { base_inflight: 4 } })
    expect(Object.keys(puts()[0]?.[2]?.body as object)).toEqual(['base_inflight'])
    expect(window.prompt).toHaveBeenCalledWith(expect.stringContaining('单号覆盖：1 个'), '4')
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining('当前有效值：2'))
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining('持久值：4'))
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining('环境变量优先'))
    expect(toast.success).not.toHaveBeenCalled(); expect(settings.busy.value).toBe(false)
  })
  it('硬动作明确全量应用并展示服务端清除数量，不带 base', async () => {
    vi.mocked(window.prompt).mockReturnValue('7')
    vi.mocked(http).mockImplementation((async (method: string) => method === 'GET' ? current : { ...reply,
      configured: { account_inflight: 7 }, persisted: { account_inflight: 7 }, account_effective: 7,
      applied_to_all: true, cleared_overrides: 1 }) as never)
    mountSettings(); await settings.edit('account_inflight')
    expect(puts()[0]?.[2]?.body).toEqual({ account_inflight: 7, apply_to_all: true })
    expect(window.prompt).toHaveBeenCalledWith(expect.stringContaining('清除全部单号覆盖'), '10')
    expect(toast.success).toHaveBeenCalledWith(expect.stringContaining('已清除单号覆盖：1'))
  })
  it.each([null, '', '1.5', 'NaN', '0', '51'])('取消或非法输入不 PUT：%s', async (raw) => {
    vi.mocked(window.prompt).mockReturnValue(raw)
    mountSettings(); await settings.edit('base_inflight')
    expect(puts()).toHaveLength(0); expect(settings.busy.value).toBe(false)
    expect(toast.warning).toHaveBeenCalledTimes(raw === null ? 0 : 1)
  })
  it('旧成功回执缺少 effective 时明确未提供，不回填输入', async () => {
    vi.mocked(http).mockImplementation((async (method: string) => method === 'GET' ? { account_inflight: 8 }
      : { ok: true, account_inflight: 4, cleared_overrides: 1 }) as never)
    mountSettings(); await settings.edit('account_inflight')
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining('当前有效值：回执未提供'))
    expect(toast.success).not.toHaveBeenCalled()
  })
  it.each([new ApiError(422, 'Request rejected'), new Error('Request rejected'), { ok: false }, {}])('失败或未确认的保存不显示已保存：%j', async (result) => {
    vi.mocked(http).mockImplementation((async (method: string) => {
      if (method === 'GET') return current
      if (result instanceof Error) throw result
      return result
    }) as never)
    mountSettings(); await settings.edit('base_inflight')
    expect(puts()).toHaveLength(1); expect(puts()[0]?.[2]?.body).toEqual({ base_inflight: 4 })
    expect(toast.error).toHaveBeenCalledTimes(1); expect(toast.success).not.toHaveBeenCalled()
    expect(toast.warning).not.toHaveBeenCalled(); expect(settings.busy.value).toBe(false)
  })
  it('GET 失败不弹输入框或写配置', async () => {
    vi.mocked(http).mockRejectedValue(new Error('Read rejected'))
    mountSettings(); await settings.edit('base_inflight')
    expect(window.prompt).not.toHaveBeenCalled(); expect(puts()).toHaveLength(0); expect(toast.error).toHaveBeenCalledTimes(1)
  })
})

describe('并发设置慢响应隔离', () => {
  it('慢 GET 期间不重复请求；切上下文后旧响应不弹框', async () => {
    const pending = deferred<unknown>()
    vi.mocked(http).mockReturnValue(pending.promise)
    mountSettings(); const first = settings.edit('base_inflight'); await settings.edit('account_inflight')
    expect(http).toHaveBeenCalledTimes(1); expect(settings.busy.value).toBe(true)
    const signal = vi.mocked(http).mock.calls[0]?.[2]?.signal
    scope.value = 'xingchi:other'; expect(signal?.aborted).toBe(true)
    pending.resolve(current); await first
    expect(window.prompt).not.toHaveBeenCalled(); expect(puts()).toHaveLength(0); expect(settings.busy.value).toBe(false)
  })
  it('慢 PUT 的旧回执不能结束新一轮忙状态或展示旧成功', async () => {
    const old = deferred<unknown>(), next = deferred<unknown>(); let writes = 0
    vi.mocked(http).mockImplementation((async (method: string) => method === 'GET' ? current
      : (++writes === 1 ? old.promise : next.promise)) as never)
    mountSettings(); const first = settings.edit('base_inflight'); await settle()
    const signal = puts()[0]?.[2]?.signal
    scope.value = 'xingchi:other'; expect(signal?.aborted).toBe(true)
    const second = settings.edit('base_inflight'); await settle()
    old.resolve(reply); await first
    expect(settings.busy.value).toBe(true); expect(toast.success).not.toHaveBeenCalled()
    next.resolve(reply); await second
    expect(settings.busy.value).toBe(false); expect(toast.success).toHaveBeenCalledTimes(1)
  })
  it.each(['disabled', 'deactivated', 'unmounted'])('%s 后取消请求并忽略晚失败', async (action) => {
    const pending = deferred<unknown>(); vi.mocked(http).mockReturnValue(pending.promise)
    mountSettings(); const operation = settings.edit('base_inflight')
    const signal = vi.mocked(http).mock.calls[0]?.[2]?.signal
    if (action === 'disabled') enabled.value = false
    if (action === 'deactivated') { shown.value = false; await nextTick() }
    if (action === 'unmounted') { wrapper!.unmount(); wrapper = null }
    expect(signal?.aborted).toBe(true)
    pending.reject(new Error('Late rejected')); await operation
    expect(toast.error).not.toHaveBeenCalled(); expect(settings.busy.value).toBe(false)
  })
})
