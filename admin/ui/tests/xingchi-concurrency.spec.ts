import { beforeEach, describe, expect, it, vi } from 'vitest'
import { http } from '@/api/http'
import { applyXingchiAccountConcurrency, concurrencyApplyText, concurrencyReceiptText, concurrencyView,
  getXingchiConcurrency, parseConcurrencyInput, saveXingchiBaseConcurrency } from '@/api/xingchi'
import { setLocale, t } from '@/i18n'

vi.mock('@/api/http', async (original) => ({ ...await original<typeof import('@/api/http')>(), http: vi.fn() }))
beforeEach(async () => { vi.clearAllMocks(); await setLocale('zh-CN') })

describe('并发设置独立字段 API', () => {
  it('GET 与两个保存动作沿用集中请求和相同取消信号', async () => {
    const signal = new AbortController().signal
    vi.mocked(http).mockResolvedValue({ ok: true })
    await getXingchiConcurrency(signal)
    expect(http).toHaveBeenLastCalledWith('GET', '/api/xingchi/concurrency', { signal })
    await saveXingchiBaseConcurrency(4, signal)
    expect(http).toHaveBeenLastCalledWith('PUT', '/api/xingchi/concurrency', { body: { base_inflight: 4 }, signal })
    await applyXingchiAccountConcurrency(10, signal)
    expect(http).toHaveBeenLastCalledWith('PUT', '/api/xingchi/concurrency', {
      body: { account_inflight: 10, apply_to_all: true }, signal,
    })
  })
  it.each(['', ' ', 'NaN', 'Infinity', '0', '-1', '51', '1.5'])('拒绝非法或非整数输入 %s', (raw) => {
    expect(parseConcurrencyInput(raw)).toBeNull()
  })
  it.each(['1', '50', ' 4 '])('接受整数边界或空白包围的输入 %s', (raw) => {
    expect(parseConcurrencyInput(raw)).toBe(Number(raw))
  })
})

describe('并发回执分层展示', () => {
  it('配置、持久值、有效值及环境优先分开，不使用保存输入推导有效值', () => {
    const receipt = { base_inflight: 4, configured: { base_inflight: 4 }, persisted: { base_inflight: 4 },
      base_effective: 2, max_inflight: 6, base_env_override: true,
      env: { base_inflight: { present: true, valid: true, value: 2 } },
      overrides: [{ id: 1 }, { id: 2 }], applied_to_all: false, cleared_overrides: 0 }
    expect(concurrencyView(receipt, 'base_inflight')).toMatchObject({ configured: 4, persisted: 4, effective: 2,
      max: 6, overrides: 2, environment: ['XINGCHI_BASE_INFLIGHT'] })
    const text = concurrencyReceiptText(receipt, 'base_inflight', t)
    expect(text).toContain('配置值：4'); expect(text).toContain('持久值：4'); expect(text).toContain('当前有效值：2')
    expect(text).toContain('环境变量优先：XINGCHI_BASE_INFLIGHT')
    expect(concurrencyApplyText(receipt, 'base_inflight', t)).toContain('全量应用：否')
  })
  it('未持久化与未知值不同，旧响应不冒充新回执字段', () => {
    expect(concurrencyView({ configured: { base_inflight: 4 }, persisted: { base_inflight: null } }, 'base_inflight').persisted).toBe('unset')
    const receipt = { account_inflight: 8, env_override: true, cleared_overrides: 2 }
    expect(concurrencyView(receipt, 'account_inflight')).toMatchObject({ configured: null, persisted: null,
      reported: 8, effective: null, appliedToAll: null, clearedOverrides: 2, environment: ['XINGCHI_ACCOUNT_INFLIGHT'] })
    const text = concurrencyReceiptText(receipt, 'account_inflight', t)
    expect(text).toContain('当前有效值：回执未提供')
    expect(text).toContain('旧版回执值：8')
    expect(text).not.toContain('当前有效值：8')
  })
  it('无效环境变量不冒称覆盖，异常数字与覆盖条目内容不直接展示', () => {
    const receipt = { configured: { base_inflight: '4' }, base_effective: NaN, max_inflight: Infinity,
      base_env_override: true, env: { base_inflight: { present: true, valid: false, value: null } },
      overrides: [{ id: 1, email: 'fixture-only', detail: 'must-not-display' }] }
    const view = concurrencyView(receipt, 'base_inflight')
    expect(view).toMatchObject({ configured: null, effective: null, max: null, environment: [], invalidEnvironment: ['XINGCHI_BASE_INFLIGHT'] })
    const text = concurrencyReceiptText(receipt, 'base_inflight', t)
    expect(text).toContain('未参与覆盖')
    expect(text).not.toMatch(/fixture-only|must-not-display|NaN|Infinity/)
  })
})
