import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent } from 'vue'
import AddAccountDrawer from '@/pages/accounts/AddAccountDrawer.vue'
import * as addApi from '@/api/account-add'
import { setLocale } from '@/i18n'

const toast = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn(), warning: vi.fn() }))
vi.mock('@/composables', async (original) => ({
  ...await original<typeof import('@/composables')>(), useToast: () => toast,
}))
vi.mock('@/api/account-add', async (original) => ({
  ...await original<typeof import('@/api/account-add')>(), importAccountsAsync: vi.fn(),
}))

const importAccountsAsync = vi.mocked(addApi.importAccountsAsync)
const Drawer = defineComponent({
  emits: ['submit', 'update:show'],
  template: '<section><slot /><button data-submit @click="$emit(\'submit\')">submit</button></section>',
})
const Button = defineComponent({ emits: ['click'], template: '<button @click="$emit(\'click\')"><slot /></button>' })
const Input = defineComponent({
  props: ['value'], emits: ['update:value'],
  template: '<textarea :value="value" @input="$emit(\'update:value\', $event.target.value)" />',
})
const Checkbox = defineComponent({
  props: ['checked', 'disabled'], emits: ['update:checked'],
  template: '<input type="checkbox" :checked="checked" :disabled="disabled" @change="$emit(\'update:checked\', $event.target.checked)" />',
})
let wrapper: VueWrapper | null = null

function mountDrawer() {
  wrapper = mount(AddAccountDrawer, {
    props: { show: true, kind: 'import', spec: { id: 'xingchi', storage_platform: 'xingchi' }, platformName: '星驰' },
    global: { stubs: { FormDrawer: Drawer, Btn: Button, FormField: { template: '<label><slot /></label>' }, NInput: Input, Checkbox } },
  })
  return wrapper
}

async function pick(text: string, name = 'records.json') {
  const input = wrapper!.find('input[type="file"]')
  const file = new File([], name, { type: 'application/json' })
  Object.defineProperty(file, 'text', { value: vi.fn().mockResolvedValue(text) })
  Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
  await input.trigger('change')
  await flushPromises()
}

beforeEach(async () => {
  vi.clearAllMocks()
  await setLocale('zh-CN')
  importAccountsAsync.mockResolvedValue({ job_id: 'job-import', status: 'running' })
})
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('导入抽屉的星驰选择闭包', () => {
  it('默认文件入口可达，粘贴入口展开后只提交仍勾选的记录', async () => {
    const view = mountDrawer()
    expect(view.find('input[type="file"]').exists()).toBe(true)
    expect(view.find('textarea').exists()).toBe(false)
    const toggle = view.findAll('button').find((item) => item.text().includes('或粘贴'))!
    await toggle.trigger('click')
    await view.find('textarea').setValue('{"key_id":1}\ninvalid-json\n{"key_id":2}')
    await flushPromises()
    expect(view.findAll('.acc-scan__row')).toHaveLength(3)
    expect(view.findAll('.acc-scan__row')[1]!.text()).toContain('第 2 行')
    expect(view.findAll('.acc-scan__row')[1]!.find('input').attributes('disabled')).toBeDefined()
    await view.findAll('.acc-scan__row')[0]!.find('input').setValue(false)
    await view.find('[data-submit]').trigger('click')
    await flushPromises()
    expect(importAccountsAsync).toHaveBeenCalledWith({ storage: 'xingchi', items: [], text: '[{"key_id":2}]', verify: false })
    expect(view.emitted('job')?.[0]?.[0]).toEqual({ job_id: 'job-import', status: 'running' })
  })

  it('文件使用相同预览和提交分支，保留文件内位置与外层记录', async () => {
    const view = mountDrawer()
    await pick('{"accounts":[{"key_id":1},null,{"key_id":2,"balance":0}]}')
    const rows = view.findAll('.acc-scan__row')
    expect(rows).toHaveLength(3)
    expect(rows[2]!.text()).toContain('records.json')
    expect(rows[2]!.text()).toContain('来源第 3 条')
    await rows[0]!.find('input').setValue(false)
    await view.find('[data-submit]').trigger('click')
    await flushPromises()
    expect(importAccountsAsync).toHaveBeenCalledWith({ storage: 'xingchi', items: [], text: '[{"key_id":2,"balance":0}]', verify: false })
  })

  it('移除文件后恢复粘贴来源，空选择不发送请求', async () => {
    const view = mountDrawer()
    await view.findAll('button').find((item) => item.text().includes('或粘贴'))!.trigger('click')
    await view.find('textarea').setValue('{"key_id":1}')
    await pick('{"key_id":2}')
    expect(view.find('textarea').exists()).toBe(false)
    await view.findAll('button').find((item) => item.text().trim() === '移除')!.trigger('click')
    await flushPromises()
    const toggle = view.findAll('button').find((item) => item.classes().includes('acc-paste-toggle'))!
    await toggle.trigger('click')
    expect(view.find('textarea').element.value).toBe('{"key_id":1}')
    await view.find('.acc-scan__row input').setValue(false)
    await view.find('[data-submit]').trigger('click')
    expect(importAccountsAsync).not.toHaveBeenCalled()
    expect(toast.error).toHaveBeenCalled()
  })

  it('文件尚未读完时不提交，读完后请求仍由当前选择构造', async () => {
    const view = mountDrawer()
    let complete!: (text: string) => void
    const file = new File([], 'records.json')
    Object.defineProperty(file, 'text', { value: () => new Promise<string>((resolve) => { complete = resolve }) })
    const input = view.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
    await input.trigger('change')
    await view.find('[data-submit]').trigger('click')
    expect(importAccountsAsync).not.toHaveBeenCalled()
    complete('{"key_id":1}')
    await flushPromises()
    await view.find('[data-submit]').trigger('click')
    await flushPromises()
    expect(importAccountsAsync).toHaveBeenCalledTimes(1)
  })
})
