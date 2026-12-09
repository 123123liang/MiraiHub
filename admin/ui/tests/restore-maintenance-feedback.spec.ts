import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, provide } from 'vue'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { NConfigProvider, NDialogProvider } from 'naive-ui'
import MaintenancePage from '@/pages/MaintenancePage.vue'
import DynamicIsland from '@/components/feedback/DynamicIsland.vue'
import { createIslandQueue, islandKey, type IslandQueue } from '@/components/feedback/islandQueue'
import * as api from '@/api/maintenance'
import { setLocale } from '@/i18n'

vi.mock('@/api/maintenance', async original => ({ ...await original<typeof import('@/api/maintenance')>(),
  getUpdateInfo: vi.fn(), getReleasesInfo: vi.fn() }))
let wrapper: VueWrapper | null = null
let queue: IslandQueue
const failure = new Error('fixture-request-failed')
function payload(available = false, error = ''): api.MaintenanceUpdatePayload {
  return { ok: true, version: '1.1.9', latest: { tag: 'v1.2.0', name: 'v1.2.0', url: '', date: '' }, available, error,
    releases_url: '', database: 'sqlite', backup_supported: true, fs_ops: false, db_exists: false, db_size: 0, db_path: '',
    backup_dir: '', backup_dir_default: '', backup_dir_is_default: true, backup_dir_writable: false, desktop_mode: false,
    commands: null, commands_cn: null, backup_note: '', mysql_backup_command: null }
}
async function settle() { await flushPromises(); await new Promise(resolve => setTimeout(resolve, 0)); await flushPromises() }
async function mountPage() {
  queue = createIslandQueue()
  const Provider = defineComponent({ setup() { provide(islandKey, queue); return () => [h(RouterView), h(DynamicIsland, { queue })] } })
  const Host = defineComponent({ setup() { return () => h(NConfigProvider, null, {
    default: () => h(NDialogProvider, null, { default: () => h(Provider) }),
  }) } })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/maintenance', component: MaintenancePage }] })
  await router.push('/maintenance'); await router.isReady()
  wrapper = mount(Host, { attachTo: document.body, global: { plugins: [createPinia(), router] } })
  await settle()
  return wrapper
}
async function check(view: VueWrapper) {
  const button = view.findAll('button').find(item => item.text().includes('检查更新'))!
  expect(button).toBeDefined()
  await button.trigger('click'); await settle()
}
beforeEach(async () => {
  vi.clearAllMocks(); await setLocale('zh-CN')
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.mocked(api.getUpdateInfo).mockResolvedValue(payload())
  vi.mocked(api.getReleasesInfo).mockResolvedValue({ version: '1.1.9', releases: [], latest: null, available: false,
    platform: '', error: '', checked: true, releases_url: '' })
})
afterEach(() => { wrapper?.unmount(); wrapper = null; queue?.dispose(); document.body.innerHTML = ''; vi.unstubAllGlobals() })

describe('check update reports the current attempt', () => {
  it('does not announce success when the first update request fails', async () => {
    vi.mocked(api.getUpdateInfo).mockRejectedValue(failure)
    const view = await mountPage()
    await check(view)
    expect(queue.history.value.some(item => item.tone === 'success')).toBe(false)
    expect(view.text()).toContain('fixture-request-failed')
  })

  it.each([false, true])('a failed check keeps cached available=%s without announcing it as new', async available => {
    vi.mocked(api.getUpdateInfo).mockResolvedValue(payload(available))
    const view = await mountPage()
    const cached = view.get('#maintenance-version').text()
    vi.mocked(api.getUpdateInfo).mockRejectedValueOnce(failure)
    await check(view)
    expect(queue.history.value.map(item => item.tone)).toEqual(['error'])
    expect(view.get('#maintenance-version').text()).toBe(cached)
    expect(document.body.textContent).toContain('fixture-request-failed')
  })

  it.each([false, true])('a successful check announces the fresh available=%s result', async available => {
    const view = await mountPage()
    vi.mocked(api.getUpdateInfo).mockResolvedValueOnce(payload(available))
    await check(view)
    expect(queue.history.value.map(item => item.tone)).toEqual(['success'])
    expect(queue.history.value[0]?.text).toContain(available ? 'v1.2.0' : '1.1.9')
    expect(document.body.textContent).toContain(available ? '发现新版本' : '已是最新')
  })

  it('keeps the existing warning when version information itself contains an error', async () => {
    const view = await mountPage()
    vi.mocked(api.getUpdateInfo).mockResolvedValueOnce(payload(true, 'fixture-version-warning'))
    await check(view)
    expect(queue.history.value.map(item => item.tone)).toEqual(['error'])
    expect(view.get('#maintenance-version').text()).toContain('fixture-version-warning')
  })

  it('preserves a successful version result when release notes fail', async () => {
    const view = await mountPage()
    vi.mocked(api.getUpdateInfo).mockResolvedValueOnce(payload(true))
    vi.mocked(api.getReleasesInfo).mockRejectedValueOnce(new Error('fixture-notes-unavailable'))
    await check(view)
    expect(view.get('#maintenance-version').text()).toContain('v1.2.0')
    expect(view.get('#maintenance-version').text()).toContain('fixture-notes-unavailable')
    expect(queue.history.value.map(item => item.tone)).toEqual(['error'])
  })
})
