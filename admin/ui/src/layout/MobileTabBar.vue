<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { appearance } from '@/theme/useAppearance'
import { effectiveTheme } from '@/theme/useTheme'
import { palette } from '@/theme/usePalette'
import { MobileTabGlass } from '@/theme/mobileTabGlass'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { Ellipsis } from 'lucide-vue-next'
import { GROUPS, PAGES_BY_KEY, groupEntry, isPageKey } from '@/router/pages'
import { groupTitle, useI18n } from '@/i18n'
import { closeMobileNav, mobileNavOpen, toggleMobileNav } from './shellState'
import { iconComponent } from './icons'

// Vue adaptation of the reference catalog's four-item, 64px floating capsule:
// 4px inset, 24px icons, travelling selection, press expansion and drag-to-select.
const route = useRoute()
const router = useRouter()
const { t, locale } = useI18n()
let glass: MobileTabGlass | null = null
let resizeObserver: ResizeObserver | null = null
let materialQuery: MediaQueryList | null = null
let motionQuery: MediaQueryList | null = null
let mounted = false
async function syncGlass(force=false): Promise<void> {
  if (!mounted || !surface.value) return
  const rect=surface.value.closest<HTMLElement>('.mobile-tabbar')?.getBoundingClientRect()
  if (!rect?.width || !rect.height) { glass?.dispose();glass=null;return }
  if (rect?.width) surface.value.style.setProperty('--tabbar-press-scale',String(1+16/rect.width))
  const p=appearance.value
  if (!p.glassEnabled || p.material !== 'liquid' || !p.glassFx || materialQuery?.matches) { glass?.dispose();glass=null;return }
  if (!glass) { glass=MobileTabGlass.create(surface.value);glass?.setPosition(activeIndex.value,true);glass?.setDragging(dragging.value);glass?.setPressed(pressed.value) }
  glass?.setSuspended(document.hidden||mobileNavOpen.value)
  glass?.setReduced(p.motion==='off'||Boolean(motionQuery?.matches))
  await glass?.configure(p,effectiveTheme.value==='dark',force)
}
function onMaterialPreference(): void { void syncGlass() }
watch([appearance,effectiveTheme,palette,locale],()=>{void nextTick(()=>syncGlass())},{flush:'post'})
const quickGroups = GROUPS.filter(group => ['overview', 'accounts', 'usage'].includes(group.key))
const destinations = computed(() => {
  void route.fullPath
  return quickGroups.map(group => '/' + groupEntry(group))
})
const activeIndex = computed(() => {
  if (mobileNavOpen.value || !isPageKey(route.name)) return 3
  const index = quickGroups.findIndex(group => group.key === PAGES_BY_KEY[route.name as keyof typeof PAGES_BY_KEY].groupKey)
  return index < 0 ? 3 : index
})
const surface = ref<HTMLElement | null>(null)
const indicator = ref<HTMLElement | null>(null)
const pressed = ref(false)
const dragging = ref(false)
const keyboardOpen = ref(false)
let pointerId: number | null = null
let startX = 0, startY = 0, position = 0
let bounds: DOMRect | null = null
let frame = 0
let suppressClick = false

function paintIndicator(value: number): void {
  if (indicator.value) indicator.value.style.transform = `translate3d(${value * 100}%,0,0)`
  glass?.setPosition(value,dragging.value)
}
function detachPointer(): void {
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  window.removeEventListener('pointercancel', cancelDrag)
  window.removeEventListener('blur', cancelDrag)
}
function cancelDrag(): void {
  if (frame) cancelAnimationFrame(frame)
  frame = 0
  if (pointerId !== null && surface.value?.hasPointerCapture?.(pointerId)) surface.value.releasePointerCapture(pointerId)
  pointerId = null
  pressed.value = false
  dragging.value = false
  bounds = null
  detachPointer()
  paintIndicator(activeIndex.value)
}
function navigate(index: number): void {
  if (index === 3) toggleMobileNav()
  else {
    closeMobileNav()
    void router.push(destinations.value[index])
  }
}
function onPointerDown(event: PointerEvent): void {
  if (!event.isPrimary || event.button !== 0 || mobileNavOpen.value) return
  cancelDrag()
  suppressClick = false
  pointerId = event.pointerId
  startX = event.clientX; startY = event.clientY
  position = activeIndex.value
  bounds = surface.value?.getBoundingClientRect() ?? null
  pressed.value = true
  window.addEventListener('pointermove', onPointerMove, { passive: false })
  window.addEventListener('pointerup', onPointerUp)
  window.addEventListener('pointercancel', cancelDrag)
  window.addEventListener('blur', cancelDrag)
}
function onPointerMove(event: PointerEvent): void {
  if (event.pointerId !== pointerId || !bounds) return
  const dx = Math.abs(event.clientX - startX), dy = Math.abs(event.clientY - startY)
  if (!dragging.value) {
    if (dy > 8 && dy > dx) { cancelDrag(); return }
    if (dx < 6 || dx <= dy) return
    dragging.value = true
    surface.value?.setPointerCapture?.(event.pointerId)
  }
  event.preventDefault()
  position = Math.max(0, Math.min(3, (event.clientX - bounds.left - 4) / Math.max(1, bounds.width - 8) * 4 - .5))
  if (!frame) frame = requestAnimationFrame(() => { frame = 0; paintIndicator(position) })
}
function onPointerUp(event: PointerEvent): void {
  if (event.pointerId !== pointerId) return
  const commit = dragging.value, index = Math.round(position)
  cancelDrag()
  if (commit) {
    suppressClick = true
    paintIndicator(index)
    navigate(index)
  }
}
function onClickCapture(event: MouseEvent): void {
  if (!suppressClick) return
  suppressClick = false
  event.preventDefault()
  event.stopImmediatePropagation()
}
function onKeydown(event: KeyboardEvent): void {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
  const items = [...(surface.value?.querySelectorAll<HTMLElement>('a,button') ?? [])]
  const current = items.indexOf(document.activeElement as HTMLElement)
  if (current < 0) return
  event.preventDefault()
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : (current + (event.key === 'ArrowRight' ? 1 : -1) + items.length) % items.length
  items[next]?.focus()
}
watch(activeIndex, () => { if (pointerId === null) paintIndicator(activeIndex.value) })
watch(pressed,value=>glass?.setPressed(value),{flush:'sync'})
watch(dragging,value=>glass?.setDragging(value),{flush:'sync'})
watch(mobileNavOpen,value=>glass?.setSuspended(document.hidden||value))
watch(keyboardOpen,()=>{void nextTick(()=>syncGlass())})
function onVisibilityChange(): void {
  if(document.hidden)cancelDrag()
  glass?.setSuspended(document.hidden||mobileNavOpen.value)
}

let visual: VisualViewport | null = null
let availableHeight = 0, viewportWidth = 0
function syncKeyboard(): void {
  const height = visual?.height ?? window.innerHeight
  if (viewportWidth !== window.innerWidth) { availableHeight = height; viewportWidth = window.innerWidth }
  const editing = document.activeElement?.matches('input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="button"]):not([type="submit"]),textarea,[contenteditable="true"]') ?? false
  if (!editing) availableHeight = Math.max(availableHeight, height)
  keyboardOpen.value = editing && availableHeight - height > 120
}
onMounted(() => {
  mounted=true
  materialQuery=window.matchMedia?.('(forced-colors: active)')??null
  motionQuery=window.matchMedia?.('(prefers-reduced-motion: reduce)')??null
  materialQuery?.addEventListener?.('change',onMaterialPreference)
  motionQuery?.addEventListener?.('change',onMaterialPreference)
  resizeObserver=typeof ResizeObserver==='function'?new ResizeObserver(()=>{void syncGlass()}):null
  if(surface.value)resizeObserver?.observe(surface.value)
  void syncGlass()
  void document.fonts?.ready.then(()=>{if(mounted)void syncGlass(true)})
  paintIndicator(activeIndex.value)
  visual = window.visualViewport
  availableHeight = visual?.height ?? window.innerHeight
  viewportWidth = window.innerWidth
  visual?.addEventListener('resize', syncKeyboard, { passive: true })
  window.addEventListener('resize', syncKeyboard, { passive: true })
  document.addEventListener('focusin', syncKeyboard)
  document.addEventListener('focusout', syncKeyboard)
  document.addEventListener('visibilitychange',onVisibilityChange)
})
onBeforeUnmount(() => {
  mounted=false
  resizeObserver?.disconnect()
  materialQuery?.removeEventListener?.('change',onMaterialPreference)
  motionQuery?.removeEventListener?.('change',onMaterialPreference)
  glass?.dispose();glass=null
  cancelDrag()
  visual?.removeEventListener('resize', syncKeyboard)
  window.removeEventListener('resize', syncKeyboard)
  document.removeEventListener('focusin', syncKeyboard)
  document.removeEventListener('focusout', syncKeyboard)
  document.removeEventListener('visibilitychange',onVisibilityChange)
})
</script>

<template>
  <nav v-show="!keyboardOpen" class="mobile-tabbar" :class="{ 'is-pressed': pressed, 'is-dragging': dragging }" :aria-label="t('shell.quickNavigation')" :inert="mobileNavOpen || undefined" data-testid="mobile-tabbar">
    <div ref="surface" class="mobile-tabbar__surface" @pointerdown="onPointerDown" @dragstart.prevent @click.capture="onClickCapture" @keydown="onKeydown">
      <span ref="indicator" class="mobile-tabbar__indicator" aria-hidden="true"><span class="mobile-tabbar__selection" /></span>
      <RouterLink v-for="(group,index) in quickGroups" :key="group.key" :to="destinations[index]" class="mobile-tabbar__item" :class="{ 'is-active': activeIndex === index }" :data-quick-group="group.key" :aria-current="activeIndex === index ? 'page' : 'false'" @click="closeMobileNav">
        <component :is="iconComponent(group.icon)" :size="24" :stroke-width="activeIndex === index ? 2 : 1.6" aria-hidden="true" />
        <span>{{ groupTitle(group.key) }}</span>
      </RouterLink>
      <button type="button" class="mobile-tabbar__item" :class="{ 'is-active': activeIndex === 3 }" data-quick-group="more" :aria-current="activeIndex === 3 ? 'page' : 'false'" :aria-expanded="mobileNavOpen" @click="toggleMobileNav">
        <Ellipsis :size="24" aria-hidden="true" /><span>{{ t('shell.more') }}</span>
      </button>
    </div>
  </nav>
</template>

<style scoped>
.mobile-tabbar{position:fixed;left:50%;bottom:calc(12px + var(--wb-safe-bottom,env(safe-area-inset-bottom,0px)));z-index:100;transform:translateX(-50%);width:min(480px,calc(100% - 72px));height:64px;-webkit-app-region:no-drag;touch-action:pan-y;user-select:none;-webkit-user-select:none}
.mobile-tabbar__surface{position:relative;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));height:64px;padding:4px;border:1px solid var(--border-strong);border-radius:999px;background:var(--surface-raised);color:var(--fg-2);box-shadow:var(--shadow-pop),inset 0 1px 0 #ffffff40;transition:transform 360ms cubic-bezier(.22,1.16,.36,1);transform-origin:center}
.mobile-tabbar__indicator{position:absolute;z-index:0;left:3px;top:3px;width:calc((100% - 6px)/4);height:56px;pointer-events:none;transition:transform 550ms cubic-bezier(.22,1.16,.36,1);will-change:transform}
.mobile-tabbar__selection{display:block;width:100%;height:100%;border-radius:999px;background:color-mix(in srgb,var(--brand) 14%,transparent);box-shadow:inset 0 1px 0 #ffffff38,inset 0 0 0 1px color-mix(in srgb,var(--brand) 12%,transparent);transition:transform 360ms cubic-bezier(.22,1.16,.36,1)}
.mobile-tabbar__item{position:relative;z-index:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;min-width:0;min-height:54px;padding:0 2px;border:0;border-radius:999px;background:transparent;color:inherit;text-decoration:none;font:inherit;font-size:11px;font-weight:500;line-height:16px;cursor:pointer;-webkit-tap-highlight-color:transparent}
.mobile-tabbar__item>svg{flex:none;pointer-events:none}.mobile-tabbar__item>span{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;pointer-events:none}
.mobile-tabbar__item.is-active{color:var(--brand);font-weight:600}.mobile-tabbar__item:focus-visible{outline:2px solid var(--brand);outline-offset:-3px}
.is-pressed .mobile-tabbar__surface{transform:scale(var(--tabbar-press-scale,1.05))}.is-dragging .mobile-tabbar__indicator{transition:none}.is-dragging .mobile-tabbar__selection{transform:scale(1.15,1.2)}
@supports ((backdrop-filter:blur(1px)) or (-webkit-backdrop-filter:blur(1px))){
 :global(html:is([data-material="frosted"],[data-material="liquid"]) .mobile-tabbar__surface){background:linear-gradient(145deg,#ffffff18,transparent 60%),color-mix(in srgb,var(--surface-raised) 64%,transparent);border-color:var(--material-edge,var(--border-strong));-webkit-backdrop-filter:blur(18px) saturate(150%);backdrop-filter:blur(18px) saturate(150%);box-shadow:inset 0 1px 0 #ffffff66,inset 0 -1px 0 #ffffff14,0 8px 28px #101b302b,0 2px 6px #101b3014}
 :global(html:is([data-material="frosted"],[data-material="liquid"]) .mobile-tabbar__selection){background:linear-gradient(145deg,#ffffff22,transparent 70%),color-mix(in srgb,var(--brand) 16%,transparent)}
}
:global(html[data-motion="off"] .mobile-tabbar__surface),:global(html[data-motion="off"] .mobile-tabbar__indicator),:global(html[data-motion="off"] .mobile-tabbar__selection){transition:none}
@media(prefers-reduced-motion:reduce){.mobile-tabbar__surface,.mobile-tabbar__indicator,.mobile-tabbar__selection{transition:none}}
@media(forced-colors:active){.mobile-tabbar__surface{background:Canvas!important;color:CanvasText;border-color:CanvasText!important;backdrop-filter:none!important;-webkit-backdrop-filter:none!important;box-shadow:none!important}.mobile-tabbar__selection{background:Highlight!important;box-shadow:none}.mobile-tabbar__item.is-active{color:HighlightText}}
@media(min-width:768px){.mobile-tabbar{display:none}}
.mobile-tabbar__surface[data-liquid-tabs-ready]{background:transparent!important;border-color:transparent!important;box-shadow:none!important;backdrop-filter:none!important;-webkit-backdrop-filter:none!important}
.mobile-tabbar__surface[data-liquid-tabs-ready] .mobile-tabbar__indicator{visibility:hidden}
.mobile-tabbar__surface[data-liquid-tabs-ready] .mobile-tabbar__item>svg,.mobile-tabbar__surface[data-liquid-tabs-ready] .mobile-tabbar__item>span{opacity:0}
</style>
