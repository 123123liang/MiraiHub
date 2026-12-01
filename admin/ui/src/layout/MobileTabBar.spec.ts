import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import MobileTabBar from './MobileTabBar.vue'
import { PAGES, rememberLastTab } from '@/router/pages'
import { mobileNavOpen, resetShellState } from './shellState'
import { setLocale } from '@/i18n'

let wrapper: VueWrapper | undefined
beforeEach(() => { localStorage.clear(); resetShellState(); setLocale('zh-CN') })
afterEach(() => { wrapper?.unmount(); wrapper=undefined; document.body.innerHTML='';resetShellState();vi.unstubAllGlobals();setLocale('zh-CN') })
async function setup(path='/overview') {
 const router=createRouter({history:createMemoryHistory(),routes:PAGES.map(page=>({path:page.path,name:page.key,component:defineComponent({template:'<p>page</p>'})}))})
 await router.push(path);await router.isReady()
 wrapper=mount(MobileTabBar,{global:{plugins:[router]},attachTo:document.body})
 await flushPromises()
 return {router,w:wrapper}
}

describe('Mobile source-style quick navigation', () => {
 it('offers three existing route groups and the full menu in one accessible capsule', async () => {
  const {w}=await setup()
  expect(w.find('nav').attributes('aria-label')).toBe('底部快捷导航')
  expect(w.findAll('a,button').map(x=>x.attributes('data-quick-group'))).toEqual(['overview','accounts','usage','more'])
  expect(w.findAll('[aria-current="page"]')).toHaveLength(1)
  expect(w.find('[aria-current="page"]').attributes('data-quick-group')).toBe('overview')
 })
 it('switches real named routes and moves the selection to the current group', async () => {
  const {w,router}=await setup()
  await w.find('[data-quick-group="accounts"]').trigger('click');await flushPromises()
  expect(router.currentRoute.value.name).toBe('accounts')
  expect(w.find('[aria-current="page"]').attributes('data-quick-group')).toBe('accounts')
  expect(w.find('.mobile-tabbar__indicator').attributes('style')).toContain('100%')
 })
 it('highlights the group for a subpage and More for other modules', async () => {
  const {w,router}=await setup('/keys')
  expect(w.find('[aria-current="page"]').attributes('data-quick-group')).toBe('usage')
  await router.push('/settings');await flushPromises()
  expect(w.find('[aria-current="page"]').attributes('data-quick-group')).toBe('more')
 })
 it('returns to the remembered page within a quick group', async () => {
  rememberLastTab('usage','keys');const {w,router}=await setup('/accounts')
  expect(w.find('[data-quick-group="usage"]').attributes('href')).toBe('/keys')
  await w.find('[data-quick-group="usage"]').trigger('click');await flushPromises()
  expect(router.currentRoute.value.name).toBe('keys')
 })
 it('opens the existing menu without changing routes, and prevents background focus', async () => {
  const {w,router}=await setup()
  await w.find('[data-quick-group="more"]').trigger('click');await nextTick()
  expect(mobileNavOpen.value).toBe(true)
  expect(router.currentRoute.value.name).toBe('overview')
  expect(w.find('nav').attributes()).toHaveProperty('inert')
  expect(w.find('[data-quick-group="more"]').attributes('aria-expanded')).toBe('true')
 })
 it('supports arrow and Home/End focus navigation without an unwanted route switch', async () => {
  const {w,router}=await setup();const first=w.find('[data-quick-group="overview"]')
  ;(first.element as HTMLElement).focus();await first.trigger('keydown',{key:'End'})
  expect((document.activeElement as HTMLElement).dataset.quickGroup).toBe('more')
  await w.find('[data-quick-group="more"]').trigger('keydown',{key:'Home'})
  expect((document.activeElement as HTMLElement).dataset.quickGroup).toBe('overview')
  await first.trigger('keydown',{key:'ArrowRight'})
  expect((document.activeElement as HTMLElement).dataset.quickGroup).toBe('accounts')
  expect(router.currentRoute.value.name).toBe('overview')
 })
 it('gets out of the way when an editable field opens a resized on-screen keyboard', async () => {
  const visual=new EventTarget() as EventTarget & {height:number};visual.height=844
  vi.stubGlobal('visualViewport',visual)
  const {w}=await setup();const input=document.createElement('input');document.body.append(input);input.focus()
  visual.height=500;visual.dispatchEvent(new Event('resize'));await nextTick()
  expect(w.find('nav').attributes('style')).toContain('display: none')
  visual.height=844;visual.dispatchEvent(new Event('resize'));await nextTick()
  expect(w.find('nav').attributes('style')||'').not.toContain('display: none')
 })
 it('updates navigation labels with the existing language preference', async () => {
  const {w}=await setup();setLocale('en-US');await nextTick()
  expect(w.find('nav').attributes('aria-label')).toBe('Quick navigation')
  expect(w.find('[data-quick-group="more"]').text()).toBe('More')
 })
})
