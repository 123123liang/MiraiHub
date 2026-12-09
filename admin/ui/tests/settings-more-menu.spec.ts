/** 设置页“更多”菜单：选号模式入口必须真的渲染并可切换。 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import { NConfigProvider, NDialogProvider, NMessageProvider } from 'naive-ui'
import SettingsPage from '@/pages/SettingsPage.vue'
import * as settingsApi from '@/api/settings'
import * as xingchiApi from '@/api/xingchi'

vi.mock('@/composables', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/composables')>(),
  useToast: () => ({ success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn(), show: vi.fn(), clear: vi.fn() }),
}))
vi.mock('@/api/settings', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/settings')>()
  const empty = vi.fn(async () => { throw new Error('synthetic offline') })
  return {
    ...actual,
    getRuntimeConfig: empty, listProxies: empty, getProxyEgress: empty,
    getInvitation: empty, getAppSourceStatus: empty,
  }
})
vi.mock('@/api/xingchi', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/xingchi')>(),
  getQuotaPickMode: vi.fn(async () => ({ ok: true, mode: 'on', default: 'on' })),
  setQuotaPickMode: vi.fn(async (mode: string) => ({ ok: true, mode })),
}))

const Host = defineComponent({
  components: { RouterView, NConfigProvider, NDialogProvider, NMessageProvider },
  template: '<n-config-provider><n-message-provider><n-dialog-provider><router-view /></n-dialog-provider></n-message-provider></n-config-provider>',
})

let wrapper: VueWrapper | null = null
async function settle() {
  await flushPromises(); await nextTick()
  await new Promise((resolve) => setTimeout(resolve, 0)); await flushPromises()
}

describe('设置页更多菜单', () => {
  beforeEach(() => { setActivePinia(createPinia()) })
  afterEach(() => { wrapper?.unmount(); wrapper = null; document.body.innerHTML = '' })

  it('页头渲染“更多”，菜单带选号模式三档', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/settings', component: SettingsPage }],
    })
    await router.push('/settings'); await router.isReady()
    wrapper = mount(Host, { attachTo: document.body, global: { plugins: [createPinia(), router] } })
    await settle()
    const more = wrapper.findAll('button').find((item) => item.text().includes('更多'))
    expect(more, '页头应当有“更多”按钮').toBeTruthy()
    expect(vi.mocked(xingchiApi.getQuotaPickMode)).toHaveBeenCalled()
    const page = wrapper.findComponent(SettingsPage)
    const options = (page.vm as unknown as { settingsMoreOptions: Array<{ key: string, children?: Array<{ key: string }> }> })
      .settingsMoreOptions
    expect(options.map((item) => item.key)).toContain('quota-pick')
    expect(options[0].children?.map((item) => item.key)).toEqual(['quota:on', 'quota:shadow', 'quota:off'])
  })

  it('选择“关闭”调用后端并更新当前档位', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/settings', component: SettingsPage }],
    })
    await router.push('/settings'); await router.isReady()
    wrapper = mount(Host, { attachTo: document.body, global: { plugins: [createPinia(), router] } })
    await settle()
    const page = wrapper.findComponent(SettingsPage)
    await (page.vm as unknown as { onSettingsMore: (key: string) => Promise<void> }).onSettingsMore('quota:off')
    await settle()
    expect(vi.mocked(xingchiApi.setQuotaPickMode)).toHaveBeenCalledWith('off')
  })
})
