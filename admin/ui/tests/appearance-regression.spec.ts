import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import ThemeStudio from '@/layout/ThemeStudio.vue'
import TrafficTrend from '@/components/charts/TrafficTrend.vue'
import BaseEmpty from '@/components/base/Empty.vue'
import { applyChartDefaults, finalizeChartOption } from '@/components/charts/options'

vi.mock('naive-ui', () => ({ NPopover: defineComponent({ template: '<aside><slot name="trigger"/><slot/></aside>' }) }))
vi.mock('@/components/feedback/islandQueue', () => ({ useIslandMessage: () => ({ success: vi.fn() }) }))
const modules = import.meta.glob('../src/theme/useAppearance.ts')
let api: any
beforeAll(async () => { const loader=modules['../src/theme/useAppearance.ts']; api=loader ? await loader() : null })
beforeEach(() => { api?.resetAppearance(); api?.initAppearance() })
function available() { console.log('OBSERVED appearance-settings=' + Boolean(api)); expect(api).toBeTruthy(); return api }

describe('Glass materials and adjustable glow', () => {
 it('offers a glass switch and solid/frosted/liquid choices in the existing studio', () => {
  const w=mount(ThemeStudio);const text=w.text();const enabled=w.find('[role=switch][aria-label="启用玻璃材质"]').exists()
  console.log('OBSERVED glass-controls='+enabled+'|'+text.includes('毛玻璃')+'|'+text.includes('液态玻璃'))
  expect(enabled).toBe(true);expect(text).toContain('实色');expect(text).toContain('毛玻璃');expect(text).toContain('液态玻璃');w.unmount()
 })
 it('applies material parameters live and persists them locally', () => {
  const a=available();a.updateAppearance({glassEnabled:true,material:'liquid',glassBlur:26,glassOpacity:60,glassSaturation:150,glowIntensity:90,glowRadius:30})
  const root=document.documentElement,saved=JSON.parse(localStorage.getItem('mh.appearance') || '{}')
  console.log('OBSERVED material='+root.dataset.material+'|'+root.style.getPropertyValue('--glass-blur')+'|'+root.style.getPropertyValue('--glass-opacity'))
  expect(root.dataset.material).toBe('liquid');expect(root.style.getPropertyValue('--glass-blur')).toBe('26px');expect(root.style.getPropertyValue('--glass-opacity')).toBe('60%');expect(saved.glowIntensity).toBe(90);expect(saved.glowRadius).toBe(30)
 })
 it('can disable glass and glow without losing the chosen parameters', () => {
  const a=available();a.updateAppearance({glassEnabled:true,material:'liquid',glowIntensity:88,glowEnabled:false});a.updateAppearance({glassEnabled:false})
  console.log('OBSERVED disabled='+document.documentElement.dataset.material+'|'+document.documentElement.dataset.glow)
  expect(document.documentElement.dataset.material).toBe('solid');expect(document.documentElement.dataset.glow).toBe('off');expect(a.appearance.value.glowIntensity).toBe(88)
  a.updateAppearance({glowEnabled:true,glassEnabled:true});expect(document.documentElement.dataset.material).toBe('liquid');expect(a.appearance.value.glowIntensity).toBe(88)
 })
 it('clamps numeric input and rejects malformed settings', () => {
  const a=available(),p=a.normalizeAppearance({glassBlur:999,glassOpacity:-2,glassSaturation:Infinity,glowIntensity:300,glowRadius:-99,material:'unknown',glowEnabled:'false'})
  console.log('OBSERVED clamped='+p.glassBlur+'|'+p.glassOpacity+'|'+p.glowIntensity+'|'+p.glowRadius)
  expect(p.glassBlur).toBe(32);expect(p.glassOpacity).toBe(0);expect(p.glowIntensity).toBe(100);expect(p.glowRadius).toBe(4);expect(p.material).toBe('frosted');expect(p.glowEnabled).toBe(true);expect(a.normalizeAppearance(null)).toEqual(a.DEFAULT_APPEARANCE)
 })
 it('restores saved values, tolerates invalid storage and resets cleanly', () => {
  const a=available();localStorage.setItem('mh.appearance',JSON.stringify({glassEnabled:true,material:'frosted',glowIntensity:74}));expect(a.readAppearance().glowIntensity).toBe(74)
  localStorage.setItem('mh.appearance','{broken');expect(a.readAppearance()).toEqual(a.DEFAULT_APPEARANCE)
  a.updateAppearance({glowIntensity:99});a.resetAppearance();console.log('OBSERVED reset-strength='+a.appearance.value.glowIntensity);expect(a.appearance.value).toEqual(a.DEFAULT_APPEARANCE)
 })
 it('strengthens the actual traffic curve using the same geometry', () => {
  const w=mount(TrafficTrend,{props:{values:[3,8,5,12]}}),bloom=w.find('.trend-bloom'),line=w.find('.trend-line')
  console.log('OBSERVED traffic-bloom='+bloom.exists())
  expect(bloom.exists()).toBe(true);expect(bloom.attributes('d')).toBe(line.attributes('d'));w.unmount()
 })
 it('updates brightness without remounting the chart or resetting keyboard selection', async () => {
  const a=available(),w=mount(TrafficTrend,{props:{values:[3,8,5,12]}});await w.find('.traffic-trend').trigger('keydown',{key:'ArrowRight'});const node=w.find('.trend-line').element,tip=w.find('.trend-tooltip').text()
  a.updateAppearance({glowStyle:'vivid',glowIntensity:95});await nextTick()
  console.log('OBSERVED glow-live='+document.documentElement.dataset.glowStyle+'|'+(w.find('.trend-line').element===node))
  expect(document.documentElement.dataset.glowStyle).toBe('vivid');expect(w.find('.trend-line').element).toBe(node);expect(w.find('.trend-tooltip').text()).toBe(tip);w.unmount()
 })
})


describe('Decoration preference and readable chart tooltips', () => {
 it('enables decorations for existing preferences and rejects non-boolean values', () => {
  const a=available()
  expect(a.DEFAULT_APPEARANCE.decorationsEnabled).toBe(true)
  for (const input of [{}, {decorationsEnabled:'false'}, {decorationsEnabled:null}]) {
   expect(a.normalizeAppearance(input).decorationsEnabled).toBe(true)
  }
  expect(a.normalizeAppearance({decorationsEnabled:false}).decorationsEnabled).toBe(false)
 })
 it('persists disabled decorations, synchronizes another tab, and resets to enabled', () => {
  const a=available();a.updateAppearance({decorationsEnabled:false})
  expect(document.documentElement.dataset.decorations).toBe('off')
  expect(a.readAppearance().decorationsEnabled).toBe(false)
  localStorage.setItem('mh.appearance',JSON.stringify({...a.appearance.value,decorationsEnabled:true}))
  window.dispatchEvent(new StorageEvent('storage',{key:'mh.appearance'}))
  expect(a.appearance.value.decorationsEnabled).toBe(true)
  a.updateAppearance({decorationsEnabled:false});a.resetAppearance()
  expect(a.readAppearance().decorationsEnabled).toBe(true)
  expect(document.documentElement.dataset.decorations).toBe('on')
 })
 it('uses the actual studio switch to unmount decorative previews and keeps controls usable', async () => {
  const w=mount(ThemeStudio),control=w.find('[role=switch][aria-label="显示装饰"]')
  expect(control.exists()).toBe(true)
  const icons=w.findAll('button svg').length
  expect(w.find('.studio-preview-sky').exists()).toBe(true)
  await control.trigger('click');await nextTick()
  expect(api.appearance.value.decorationsEnabled).toBe(false)
  expect(w.find('.studio-preview-sky').exists()).toBe(false)
  expect(w.findAll('.studio-swatch-fill').length).toBeGreaterThan(0)
  expect(w.findAll('button svg').length).toBeGreaterThan(0)
  expect(w.findAll('button svg').length).toBeLessThan(icons)
  await control.trigger('click');await nextTick()
  expect(w.find('.studio-preview-sky').exists()).toBe(true);w.unmount()
 })
 it('keeps caller tooltip classes and formatters across both chart defaults and finalization', () => {
  const formatter=vi.fn(()=> 'original detail'),input={tooltip:{trigger:'item',className:'custom mh-chart-tooltip custom',formatter,confine:false},series:[{type:'pie',data:[1]}]}
  const result=finalizeChartOption(applyChartDefaults(input)) as any
  expect(result.tooltip.className.split(/\s+/).sort()).toEqual(['custom','mh-chart-tooltip'])
  expect(result.tooltip.formatter).toBe(formatter)
  expect(result.tooltip.confine).toBe(false)
  expect(result.tooltip.renderMode).toBe('html')
  expect(input.tooltip.className).toBe('custom mh-chart-tooltip custom')
  expect((finalizeChartOption({tooltip:{trigger:'axis',className:'axis'},series:[]}) as any).tooltip.className).toContain('axis')
  expect((finalizeChartOption({tooltip:{renderMode:'richText'},series:[]}) as any).tooltip.renderMode).toBe('richText')
 })
})

it('removes empty-state decoration but retains its message, action and functional fallback', async () => {
 const w=mount(BaseEmpty,{props:{title:'No results',description:'Try another filter'},slots:{default:'<button>Retry</button>'}})
 expect(w.find('.mh-ill').exists()).toBe(true)
 api.updateAppearance({decorationsEnabled:false});await nextTick()
 expect(w.find('.mh-ill').exists()).toBe(false)
 expect(w.find('.mh-empty__art').exists()).toBe(false)
 expect(w.find('.mh-empty__icon svg').exists()).toBe(true)
 expect(w.text()).toContain('Try another filter');expect(w.find('button').text()).toBe('Retry')
 api.updateAppearance({decorationsEnabled:true});await nextTick()
 expect(w.find('.mh-ill').exists()).toBe(true);w.unmount()
})
