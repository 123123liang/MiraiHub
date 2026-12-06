import { beforeEach, describe, expect, it } from 'vitest'
import { setLocale } from '@/i18n'
import {
  buildModelEditPlan, describeSyncResult, filterModelRows, modelEditForm,
  toModelRows, vendorOptions, type ModelConfigItem, type ModelSyncPayload,
} from '@/api/models'

function item(overrides: Partial<ModelConfigItem> = {}): ModelConfigItem {
  return {
    id: 1, level: 'system', platform: 'workbuddy', realm: '', platform_label: 'WorkBuddy',
    model_id: 'gpt-6.1-sol', client_id: 'gpt-6.1-sol-workbuddy', upstream_id: 'gpt-6.1-sol',
    caps: { context_window: 128000, max_output_tokens: 16000, supports_images: false,
      supports_reasoning: true, supports_tools: true, reasoning_efforts: ['low'],
      default_reasoning_effort: 'low' },
    enabled: true, note: '', sort: null, description: '',
    metadata: { name: 'gpt-6.1-sol' }, model_type: 'text', tags: ['reasoning'],
    billing_mode: 'token_multiplier', credit_multiplier: 1, credits_raw: 'x1.00',
    is_free: false, plan_free: null, video_capability: null, official_visible: true,
    official_order: 0, created_at: null, ...overrides,
  }
}

function crossPlatformItems(): ModelConfigItem[] {
  return [
    item(),
    item({ id: 2, platform: 'xingchi', platform_label: '星驰',
      client_id: 'gpt-6.1-sol-xingchi', enabled: false,
      caps: { supports_reasoning: true, reasoning_efforts: ['high'], default_reasoning_effort: 'high' } }),
    item({ id: 3, platform: 'qoder-intl', platform_label: 'Qoder 国际版', realm: 'intl',
      model_id: 'model-alias', upstream_id: 'model-alias', client_id: 'model-alias-qoder-intl', caps: {} }),
  ]
}

beforeEach(async () => { await setLocale('zh-CN') })

describe('模型渠道与既有合并合同', () => {
  it('从全部 refs 识别渠道，同时保留厂商、主调用名、别名及每个平台', () => {
    const input = crossPlatformItems()
    const before = JSON.stringify(input)
    const rows = toModelRows(input)
    expect(rows).toHaveLength(1)
    const row = rows[0]
    expect(row.vendor).toBe('openai')
    expect(row.vendorLabel).toBe('OpenAI')
    expect(row.channel).toBe('xingchi')
    expect(row.channelLabel).toBe('星驰')
    expect(row.callId).toBe('gpt-6.1-sol-workbuddy')
    expect(row.aliases).toEqual(expect.arrayContaining(['gpt-6.1-sol-xingchi', 'model-alias-qoder-intl']))
    expect(new Set(row.configIds)).toEqual(new Set([1, 2, 3]))
    expect(new Set(row.platforms.map((ref) => ref.platform)))
      .toEqual(new Set(['workbuddy', 'xingchi', 'qoder-intl']))
    expect(row.caps.reasoning_efforts).toEqual(['low', 'high'])
    expect(row.caps.default_reasoning_effort).toBe('low')
    expect(JSON.stringify(input)).toBe(before)
  })

  it('渠道和厂商均可筛选，并与平台筛选共同作用', () => {
    const rows = toModelRows(crossPlatformItems())
    expect(vendorOptions(rows)).toEqual(expect.arrayContaining([
      { value: 'openai', label: 'OpenAI' }, { value: 'xingchi', label: '星驰' },
    ]))
    expect(filterModelRows(rows, { vendor: 'xingchi' })).toHaveLength(1)
    expect(filterModelRows(rows, { vendor: 'openai' })).toHaveLength(1)
    expect(filterModelRows(rows, { vendor: 'xingchi', platform: 'workbuddy' })).toHaveLength(1)
    expect(filterModelRows(rows, { vendor: 'openai', platform: 'xingchi' })).toHaveLength(1)
    expect(filterModelRows(rows, { vendor: 'xingchi', platform: 'loomy' })).toEqual([])
    expect(filterModelRows(rows, { vendor: 'deepseek', platform: 'xingchi' })).toEqual([])
  })

  it.each(['星驰', 'model-alias-qoder-intl', 'model-alias', 'gpt-6.1-sol-workbuddy', 'OpenAI'])
  ('搜索保留渠道、别名、上游及主调用名：%s', (q) => {
    expect(filterModelRows(toModelRows(crossPlatformItems()), { q })).toHaveLength(1)
  })

  it('非渠道平台不新增渠道，厂商与平台显示保持原值', () => {
    const [row] = toModelRows([item({ metadata: { name: 'deepseek-v4.1-flash' },
      model_id: 'deepseek-v4.1-flash', upstream_id: 'deepseek-v4.1-flash',
      client_id: 'deepseek-v4.1-flash-workbuddy' })])
    expect(row.vendor).toBe('deepseek')
    expect(row.channel).toBe('')
    expect(row.channelLabel).toBe('')
    expect(row.platforms[0].platformLabel).toBe('WorkBuddy')
    expect(vendorOptions([row]).some((option) => option.value === 'xingchi')).toBe(false)
  })

  it('渠道识别复用区域后缀归一', () => {
    const [row] = toModelRows([item({ platform: 'xingchi-intl' })])
    expect(row.channel).toBe('xingchi')
    expect(row.platforms[0].platform).toBe('xingchi-intl')
  })

  it('语言切换使用当前渠道标签且不改变厂商', async () => {
    await setLocale('en-US')
    const rows = toModelRows(crossPlatformItems())
    expect(rows[0].vendorLabel).toBe('OpenAI')
    expect(rows[0].channelLabel).toBe('Xingchi')
    expect(vendorOptions(rows)).toContainEqual({ value: 'xingchi', label: 'Xingchi' })
    expect(filterModelRows(rows, { q: 'Xingchi' })).toHaveLength(1)
  })
})

describe('只读推理信息与编辑提交保持', () => {
  it('未改表单不产生提交，改展示名仍更新全部 refs 且不提交只读字段', () => {
    const [row] = toModelRows(crossPlatformItems())
    const form = modelEditForm(row)
    expect(buildModelEditPlan(row, form)).toEqual({ updates: [], changed: false, error: '' })
    form.note = '模型显示名'
    const plan = buildModelEditPlan(row, form)
    expect(plan.error).toBe('')
    expect(plan.changed).toBe(true)
    expect(new Set(plan.updates.map((update) => update.id))).toEqual(new Set([1, 2, 3]))
    for (const update of plan.updates) {
      expect(update.body).toEqual({ enabled: update.id !== 2, note: '模型显示名' })
    }
  })

  it('能力编辑继续使用原字段集合，推理档位和渠道不进入 PATCH', () => {
    const [row] = toModelRows(crossPlatformItems())
    const form = modelEditForm(row)
    form.supportsTools = false
    const plan = buildModelEditPlan(row, form)
    expect(plan.updates).toHaveLength(3)
    for (const update of plan.updates) {
      expect(Object.keys(update.body.caps || {}).sort()).toEqual([
        'context_window', 'max_output_tokens', 'supports_images', 'supports_reasoning', 'supports_tools',
      ])
      expect(update.body.caps?.supports_tools).toBe(false)
      expect(update.body.caps).not.toHaveProperty('reasoning_efforts')
      expect(update.body.caps).not.toHaveProperty('default_reasoning_effort')
      expect(update.body).not.toHaveProperty('channel')
    }
  })

  it('缺失档位保持缺失，不在前端推导默认值', () => {
    const [row] = toModelRows([item({ caps: {} })])
    expect(row.caps.reasoning_efforts).toBeUndefined()
    expect(row.caps.default_reasoning_effort).toBeUndefined()
    expect(buildModelEditPlan(row, modelEditForm(row)).changed).toBe(false)
  })

  it('同步仍区分 skipped 与 problems', () => {
    const payload: ModelSyncPayload = { total_fetched: 1, added: 1, updated: 0, total_in_db: 1,
      enabled: 1, platforms: {}, problems: {}, skipped: { xingchi: 'no active account' } }
    expect(describeSyncResult(payload)).toBe('+1 新增，~0 更新，共 1 个')
    expect(describeSyncResult({ ...payload, problems: { qoder: 'catalog unavailable' } }))
      .toBe('+1 新增，~0 更新，共 1 个；未取到：qoder')
  })
})
