import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, type EffectScope } from 'vue'
import { http } from '@/api/http'
import { useJob, type JobSnapshot } from '@/composables/useJob'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
async function settle() { for (let index = 0; index < 6; index += 1) await Promise.resolve() }
const scopes: EffectScope[] = []
function mountJob(options: Parameters<typeof useJob>[1] = {}) {
  const scope = effectScope(); scopes.push(scope)
  return scope.run(() => useJob(undefined, options))!
}
function snapshot(job_id: string, status = 'running'): JobSnapshot { return { job_id, status, done: 1, total: 2 } }
beforeEach(() => { vi.useFakeTimers(); vi.mocked(http).mockReset() })
afterEach(() => { for (const scope of scopes.splice(0)) scope.stop(); vi.useRealTimers() })

describe('任务轮询代次', () => {
  it('新任务立即发起，旧完成响应不覆盖、回调或停止新任务', async () => {
    const old = deferred<JobSnapshot>(); const current = deferred<JobSnapshot>()
    vi.mocked(http).mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const onFinish = vi.fn(); const job = mountJob({ onFinish })
    job.start('job-a')
    const oldSignal = vi.mocked(http).mock.calls[0]![2]!.signal!
    job.start('job-b')
    expect(http).toHaveBeenCalledTimes(2)
    expect(oldSignal.aborted).toBe(true)
    old.resolve(snapshot('job-a', 'finished')); await settle()
    expect(job.snapshot.value).toBeNull()
    expect(job.polling.value).toBe(true)
    expect(onFinish).not.toHaveBeenCalled()
    current.resolve(snapshot('job-b', 'finished')); await settle()
    expect(job.snapshot.value?.job_id).toBe('job-b')
    expect(onFinish).toHaveBeenCalledTimes(1)
    expect(onFinish).toHaveBeenCalledWith(snapshot('job-b', 'finished'))
    expect(vi.getTimerCount()).toBe(0)
  })

  it('旧失败和 finally 不清除新在途请求，也不新增轮询', async () => {
    const old = deferred<JobSnapshot>(); const current = deferred<JobSnapshot>(); const next = deferred<JobSnapshot>()
    vi.mocked(http).mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise).mockReturnValueOnce(next.promise)
    const onError = vi.fn(); const job = mountJob({ onError, intervalMs: 300 })
    job.start('job-a'); job.start('job-b')
    old.reject(new Error('unavailable')); await settle()
    expect(job.error.value).toBeNull()
    expect(onError).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
    job.start('job-b'); await vi.advanceTimersByTimeAsync(900)
    expect(http).toHaveBeenCalledTimes(2)
    current.resolve(snapshot('job-b')); await settle()
    expect(vi.getTimerCount()).toBe(1)
    await vi.advanceTimersByTimeAsync(300)
    expect(http).toHaveBeenCalledTimes(3)
    expect(vi.mocked(http).mock.calls[2]![1]).toBe('/api/growth/job/job-b')
    next.resolve(snapshot('job-b', 'finished')); await settle()
  })

  it.each(['running', 'finished'])('新快照已显示后，旧 %s 响应不覆盖或改写定时器', async (oldStatus) => {
    const old = deferred<JobSnapshot>(); const current = deferred<JobSnapshot>()
    vi.mocked(http).mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const onFinish = vi.fn(); const job = mountJob({ onFinish })
    job.start('job-a'); job.start('job-b')
    current.resolve(snapshot('job-b')); await settle()
    expect(vi.getTimerCount()).toBe(1)
    old.resolve(snapshot('job-a', oldStatus)); await settle()
    expect(job.snapshot.value?.job_id).toBe('job-b')
    expect(job.polling.value).toBe(true)
    expect(onFinish).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(1)
  })

  it.each(['resolve', 'reject'] as const)('停止后慢响应 %s 不写回或回调，允许同 ID 新代次', async (outcome) => {
    const old = deferred<JobSnapshot>(); const current = deferred<JobSnapshot>()
    vi.mocked(http).mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const onFinish = vi.fn(); const onError = vi.fn(); const job = mountJob({ onFinish, onError })
    job.start('job-a'); job.stop()
    expect(vi.mocked(http).mock.calls[0]![2]!.signal!.aborted).toBe(true)
    job.start('job-a')
    if (outcome === 'resolve') old.resolve(snapshot('job-a', 'finished'))
    else old.reject(new Error('unavailable'))
    await settle()
    expect(job.snapshot.value).toBeNull()
    expect(job.error.value).toBeNull()
    expect(job.polling.value).toBe(true)
    expect(onFinish).not.toHaveBeenCalled(); expect(onError).not.toHaveBeenCalled()
    current.resolve(snapshot('job-a', 'finished')); await settle()
    expect(onFinish).toHaveBeenCalledTimes(1)
  })

  it('当前请求失败仍提示并重试，停止保留已经显示的快照', async () => {
    const error = new Error('unavailable')
    vi.mocked(http).mockRejectedValueOnce(error).mockResolvedValueOnce(snapshot('job-a'))
    const onError = vi.fn(); const job = mountJob({ onError, pollUrl: '/api/accounts/job/', intervalMs: 1 })
    job.start('job-a'); await settle()
    expect(onError).toHaveBeenCalledTimes(1)
    expect(onError).toHaveBeenCalledWith(error)
    expect(job.polling.value).toBe(true)
    await vi.advanceTimersByTimeAsync(299); expect(http).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1); await settle()
    expect(vi.mocked(http).mock.calls[1]![1]).toBe('/api/accounts/job/job-a')
    expect(job.error.value).toBeNull()
    job.stop()
    expect(job.snapshot.value?.job_id).toBe('job-a')
    expect(vi.getTimerCount()).toBe(0)
  })

  it('完成回调立即启动新任务时，旧 finally 不解除新请求占用', async () => {
    const current = deferred<JobSnapshot>()
    vi.mocked(http).mockResolvedValueOnce(snapshot('job-a', 'finished')).mockReturnValueOnce(current.promise)
    let job!: ReturnType<typeof useJob>
    job = mountJob({ onFinish: (value) => { if (value.job_id === 'job-a') job.start('job-b') } })
    job.start('job-a'); await settle()
    expect(http).toHaveBeenCalledTimes(2)
    expect(job.polling.value).toBe(true)
    expect(job.snapshot.value).toBeNull()
    current.resolve(snapshot('job-b')); await settle()
    expect(job.snapshot.value?.job_id).toBe('job-b')
    expect(vi.getTimerCount()).toBe(1)
  })

  it('作用域销毁取消在途请求并抑制未遵守取消信号的结果', async () => {
    const pending = deferred<JobSnapshot>(); const onFinish = vi.fn()
    vi.mocked(http).mockReturnValueOnce(pending.promise)
    const job = mountJob({ onFinish }); job.start('job-a')
    scopes[0]!.stop()
    expect(vi.mocked(http).mock.calls[0]![2]!.signal!.aborted).toBe(true)
    pending.resolve(snapshot('job-a', 'finished')); await settle()
    expect(job.snapshot.value).toBeNull(); expect(onFinish).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
  })
})
