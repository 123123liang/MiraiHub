/**
 * 把 Canvas 折射渲染接到界面上。
 *
 * 与 backdrop-filter 的分工：
 *   · glassFx 关闭 → 仍由 backdrop-filter 出图（纯模糊 + 饱和，零 JS 成本）
 *   · glassFx 开启 → 原生玻璃透光 + 缓存的 canvas 边缘折射：
 *     有折射位移、有色散、有边缘高光、有磨砂颗粒，柔化拉满就是磨砂。
 *
 * 目标集合每次重绘时按选择器重新解析，所以路由切换、KeepAlive 回场、
 * 登录页与后台共用同一套逻辑，不需要在每个页面单独接线。
 */
import { watch } from 'vue'
import { appearance } from '@/theme/useAppearance'
import { palette } from '@/theme/usePalette'
import { effectiveTheme } from '@/theme/useTheme'
import { GlassFx } from '@/theme/glassFx'
import { createBackdrop } from '@/theme/wallpapers'

/** Static workspace surfaces share the sampled material; the island uses native composition. */
const SELECTOR = '.mh-card,.mh-kpi,.login__card,.page-header--illustrated,.sn-status,.settings-card,.settings-nav,.acc-card,.mh-filter,.pf-card,.cr-card,.side:not(.drawer),.drawer-panel,.n-drawer,.n-dropdown-menu,.n-base-select-menu,.n-popover'

let instance: GlassFx | null = null
let active = false
let scrollSettle = 0
let lightFrame = 0
let pointer: { x: number; y: number; target: HTMLElement } | null = null
let backdropKey = ''

function sync(): void {
  if (!instance) return
  const p = appearance.value
  if (!p.glassEnabled || !p.glassFx) {
    document.documentElement.style.removeProperty('--glass-fx-softness')
    clearTimeout(scrollSettle)
    if (lightFrame) cancelAnimationFrame(lightFrame)
    lightFrame = 0
    pointer = null
    if (active) {
      instance.stop()
      active = false
    }
    return
  }
  const liquid = p.material === 'liquid'
  // The displayed softness value is measured in CSS pixels, as in the reference.
  const softness = p.glassSoftness
  document.documentElement.style.setProperty('--glass-fx-softness', `${softness}px`)
  instance.setTuning({
    softness,
    refraction: p.glassRefraction,
    dispersion: p.glassDispersion,
    thickness: p.glassThickness,
    grain: p.glassGrain,
  })
  // 不透明度映射成 canvas 侧的前景 lerp：越透，折射结果露得越多。
  instance.setLook(liquid ? 0 : (p.glassOpacity / 100) * 0.55, p.glassSaturation / 100, p.glassOpacity / 100)
  // 采样的必须是屏幕上那一层壁纸，否则玻璃透出的是一张错图。
  const nextBackdropKey = JSON.stringify([p.wallpaper, p.wallpaperSrc, p.wallpaperBlur, p.wallpaperDim])
  if (!active || backdropKey !== nextBackdropKey) {
    backdropKey = nextBackdropKey
    const painter = createBackdrop(p, () => instance?.refreshPalette())
    instance.setBackdrop(painter ? (ctx, w, h) => {
      // Match the fixed CSS wallpaper's overscan, dimming and user blur.
      ctx.save()
      ctx.translate(-w * 0.06, -h * 0.08)
      if (p.wallpaperBlur) ctx.filter = `blur(${p.wallpaperBlur * w / Math.max(1, window.innerWidth)}px)`
      painter(ctx, w * 1.12, h * 1.16)
      ctx.restore()
      if (p.wallpaperDim) {
        ctx.fillStyle = `rgba(0,0,0,${p.wallpaperDim / 145})`
        ctx.fillRect(0, 0, w, h)
      }
    } : null)
  }
  instance.start(SELECTOR)
  active = true
}

/**
 * Scroll reprojects the same curved material. The settle timer only clears the
 * interaction flag; it never changes optics or requests a final repaint.
 */
function onScroll(): void {
  if (!active) return
  instance?.setScrollMode(true)
  clearTimeout(scrollSettle)
  scrollSettle = window.setTimeout(() => instance?.setScrollMode(false), 160)
}

function onResize(): void {
  if (!active) return
  instance?.refreshPalette()
}
function onSurfaceSettled(event: Event): void {
  if (active && event.target instanceof Element && event.target.matches(SELECTOR)) instance?.invalidate()
}

/** Only update the hovered surface's CSS highlight, never the pixel renderer. */
function onPointerMove(event: PointerEvent): void {
  if (!active || !appearance.value.decorationsEnabled || !(event.target instanceof Element)) return
  const target = event.target.closest<HTMLElement>(SELECTOR)
  if (!target) return
  pointer = { x: event.clientX, y: event.clientY, target }
  if (lightFrame) return
  lightFrame = requestAnimationFrame(() => {
    lightFrame = 0
    if (!pointer?.target.isConnected || document.documentElement.hasAttribute('data-glass-scrolling')) return
    const { target, x, y } = pointer
    const rect = target.getBoundingClientRect()
    target.style.setProperty('--glass-light-x', `${Math.max(0, Math.min(100, (x - rect.left) / Math.max(1, rect.width) * 100))}%`)
    target.style.setProperty('--glass-light-y', `${Math.max(0, Math.min(100, (y - rect.top) / Math.max(1, rect.height) * 100))}%`)
  })
}

export function initGlassFx(): void {
  if (instance || typeof window === 'undefined') return
  instance = new GlassFx()
  watch(appearance, sync, { flush: 'post' })
  // 调色板/主题变化会换掉背景色场的取色，像素源必须重画。
  watch([palette, effectiveTheme], () => instance?.refreshPalette())
  window.addEventListener('scroll', onScroll, { capture: true, passive: true })
  window.addEventListener('resize', onResize, { passive: true })
  window.addEventListener('pointermove', onPointerMove, { passive: true })
  // Drawer/menu transforms change their viewport crop without resizing them.
  document.addEventListener('transitionend', onSurfaceSettled)
  document.addEventListener('animationend', onSurfaceSettled)
  sync()
}
