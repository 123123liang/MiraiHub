import { afterEach, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, nextTick, provide, shallowRef } from 'vue'
import AccountInflightBadge from '@/pages/accounts/AccountInflightBadge.vue'
import { XINGCHI_INFLIGHT, type InflightSnapshot } from '@/composables/useXingchiInflight'

let wrapper: VueWrapper | null = null
const Tip = defineComponent({ props: ['content'], template: '<span :title="content"><slot /></span>' })
afterEach(() => { wrapper?.unmount(); wrapper = null })

describe('在途叶子徽标', () => {
  it('流值优先，稀疏缺ID清零，清流后恢复列表fallback', async () => {
    const live = shallowRef<InflightSnapshot | null>(null)
    wrapper = mount(defineComponent({ setup() {
      provide(XINGCHI_INFLIGHT, live)
      return () => h(AccountInflightBadge, { accountId: 1, inflight: 4, inflightLimit: 8 })
    } }), { global: { stubs: { TitleTip: Tip } } })
    expect(wrapper.find('.acc-inflight').text()).toContain('4')
    live.value = { revision: 1, counts: { '1': 2 } }; await nextTick()
    expect(wrapper.find('.acc-inflight').text()).toContain('2')
    live.value = { revision: 2, counts: {} }; await nextTick()
    expect(wrapper.find('.acc-inflight').text()).toContain('0')
    expect(wrapper.find('.acc-inflight').classes()).not.toContain('is-live')
    live.value = null; await nextTick()
    expect(wrapper.find('.acc-inflight').text()).toContain('4')
    expect(wrapper.attributes('title')).toContain('8')
  })
  it('缺值或非法fallback显示未知，limit只显示合法正整数', async () => {
    wrapper = mount(AccountInflightBadge, { props: { accountId: 1, inflight: null, inflightLimit: null }, global: { stubs: { TitleTip: Tip } } })
    expect(wrapper.text()).toContain('—')
    await wrapper.setProps({ inflight: -1, inflightLimit: 0 })
    expect(wrapper.text()).toContain('—'); expect(wrapper.attributes('title')).toContain('—')
    await wrapper.setProps({ inflight: 0, inflightLimit: 3 })
    expect(wrapper.text()).toContain('0'); expect(wrapper.attributes('title')).toContain('3')
  })
})
