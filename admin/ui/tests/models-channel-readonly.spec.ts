import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NInput, NMessageProvider, NSelect } from 'naive-ui'
import { FormDrawer } from '@/components'
import { setLocale } from '@/i18n'
import ModelsPage from '@/pages/ModelsPage.vue'
import * as modelsApi from '@/api/models'
import type { ModelConfigItem } from '@/api/models'

vi.mock('@/api/models', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/models')>()
  return { ...actual, listModelConfigs: vi.fn(), listModelHealth: vi.fn(), syncModels: vi.fn(),
    batchToggleModels: vi.fn(), updateModelConfig: vi.fn(), deleteModelConfig: vi.fn(), speedTestModel: vi.fn() }
})

function item(overrides: Partial<ModelConfigItem> = {}): ModelConfigItem {
  return {
    id: 1, level: 'system', platform: 'xingchi', realm: '', platform_label: '星驰',
    model_id: 'gpt-6.1-sol', client_id: 'gpt-6.1-sol-xingchi', upstream_id: 'gpt-6.1-sol',
    caps: { context_window: 128000, max_output_tokens: 16000, supports_images: false,
      supports_reasoning: true, supports_tools: true, reasoning_efforts: ['low', 'high'],
      default_reasoning_effort: 'high' },
    enabled: true, note: '', sort: null, description: '', metadata: {}, model_type: 'text',
    tags: ['reasoning'], billing_mode: 'token_multiplier', credit_multiplier: 1, credits_raw: 'x1.00',
    is_free: false, plan_free: null, video_capability: null, official_visible: true,
    official_order: 0, created_at: null, ...overrides,
  }
}

const Host = defineComponent({
  components: { RouterView, NConfigProvider, NMessageProvider, NDialogProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>',
})
let mounted: VueWrapper | null = null
async function flush(): Promise<void> {
  await flushPromises()
  await nextTick()
  await flushPromises()
}
async function mountPage(items: ModelConfigItem[]) {
  vi.mocked(modelsApi.listModelConfigs).mockResolvedValue({ items, platforms: [], official_total: items.length })
  vi.mocked(modelsApi.listModelHealth).mockResolvedValue({ items: [] } as never)
  const router = createRouter({ history: createMemoryHistory(),
    routes: [{ path: '/models', name: 'models', component: ModelsPage }] })
  await router.push('/models')
  await router.isReady()
  mounted = mount(Host, { global: { plugins: [createPinia(), router] }, attachTo: document.body })
  await flush()
  await flush()
  return { wrapper: mounted, router }
}
function capabilityRow(label: string): HTMLElement {
  const row = Array.from(document.querySelectorAll<HTMLElement>('.models-edit-caps__row'))
    .find((node) => node.querySelector('.models-edit-caps__label')?.textContent === label)
  expect(row).toBeTruthy()
  return row!
}

beforeEach(async () => {
  vi.clearAllMocks()
  await setLocale('zh-CN')
})
afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
})

describe('ModelsPage 渠道与只读档位', () => {
  it('标题显示渠道角标，厂商与渠道筛选复用既有 query', async () => {
    const { wrapper, router } = await mountPage([item()])
    expect(wrapper.find('.models-name__title').text()).toContain('星驰')
    const vendorSelect = wrapper.findAllComponents(NSelect)[0]
    expect(vendorSelect.props('options')).toEqual(expect.arrayContaining([
      { value: 'openai', label: 'OpenAI' }, { value: 'xingchi', label: '星驰' },
    ]))
    vendorSelect.vm.$emit('update:value', 'xingchi')
    await flush()
    expect(router.currentRoute.value.query.vendor).toBe('xingchi')
    expect(wrapper.find('.models-name__text').text()).toBe('gpt-6.1-sol')
  })

  it('其它平台不显示渠道角标', async () => {
    const { wrapper } = await mountPage([item({ platform: 'workbuddy', platform_label: 'WorkBuddy',
      client_id: 'gpt-6.1-sol-workbuddy' })])
    expect(wrapper.find('.models-name__title').text()).not.toContain('星驰')
    expect(wrapper.find('.models-name__text').text()).toBe('gpt-6.1-sol')
  })

  it('档位和默认档位以只读文本显示，普通编辑仍只发送原字段', async () => {
    vi.mocked(modelsApi.updateModelConfig).mockResolvedValue({ ok: true } as never)
    const { wrapper } = await mountPage([item()])
    await wrapper.find('.models-name').trigger('click')
    await flush()
    const efforts = capabilityRow('思考档位')
    const defaultEffort = capabilityRow('默认档位')
    expect(efforts.querySelector('.models-edit-caps__value')?.textContent?.trim()).toBe('low / high')
    expect(defaultEffort.querySelector('.models-edit-caps__value')?.textContent?.trim()).toBe('high')
    for (const row of [efforts, defaultEffort]) {
      expect(row.querySelector('input, button, select, textarea, [role="switch"]')).toBeNull()
    }
    const drawer = wrapper.findAllComponents(FormDrawer).find((component) => component.props('show'))!
    drawer.findComponent(NInput).vm.$emit('update:value', '模型显示名')
    await flush()
    drawer.vm.$emit('submit')
    await flush()
    expect(modelsApi.updateModelConfig).toHaveBeenCalledTimes(1)
    expect(modelsApi.updateModelConfig).toHaveBeenCalledWith(1, { enabled: true, note: '模型显示名' })
  })

  it('缺失档位显示占位符，不添加默认映射', async () => {
    const { wrapper } = await mountPage([item({ caps: {} })])
    await wrapper.find('.models-name').trigger('click')
    await flush()
    for (const label of ['思考档位', '默认档位']) {
      expect(capabilityRow(label).querySelector('.models-edit-caps__value')?.textContent?.trim()).toBe('—')
    }
    expect(modelsApi.updateModelConfig).not.toHaveBeenCalled()
  })
})
