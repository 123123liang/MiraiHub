import { readonly, ref, watch } from 'vue'
import { WALLPAPER_IDS, wallpaperById } from './wallpapers'
import { effectiveTheme } from './useTheme'

export interface AppearanceSettings {
  motion: 'always' | 'once' | 'off'
  decorationsEnabled: boolean
  glassEnabled: boolean
  material: 'frosted' | 'liquid'
  glassBlur: number
  glassOpacity: number
  glassSaturation: number
  glowEnabled: boolean
  glowStyle: 'soft' | 'vivid'
  glowIntensity: number
  glowRadius: number
  /** 'none' | 预设 id | 'custom' */
  wallpaper: string
  /** 自定义壁纸的 dataURL；预设壁纸为空串。 */
  wallpaperSrc: string
  /** 压暗 0-100，换算成 brightness。 */
  wallpaperDim: number
  /** 壁纸虚化 px；玻璃要压在上面时调 0 更锐。 */
  wallpaperBlur: number
  /** 走 Canvas 逐像素折射渲染（而不是只靠 backdrop-filter）。 */
  glassFx: boolean
  /** 玻璃后面那层有多糊；拉满即磨砂。 */
  glassSoftness: number
  /** 边缘折射强度。 */
  glassRefraction: number
  /** RGB 分离采样量，即色散。 */
  glassDispersion: number
  /** 折射影响带宽。 */
  glassThickness: number
  /** 磨砂颗粒。 */
  glassGrain: number
}

export const DEFAULT_APPEARANCE: Readonly<AppearanceSettings> = Object.freeze({
  motion: 'always', decorationsEnabled: true, glassEnabled: false, material: 'frosted', glassBlur: 18, glassOpacity: 82,
  glassSaturation: 130, glowEnabled: true, glowStyle: 'soft', glowIntensity: 45, glowRadius: 18,
  wallpaper: 'none', wallpaperSrc: '', wallpaperDim: 0, wallpaperBlur: 0,
  glassFx: false, glassSoftness: 8, glassRefraction: 56, glassDispersion: 22, glassThickness: 26, glassGrain: 16,
})
const STORAGE_KEY = 'mh.appearance'
const numeric = (value: unknown, fallback: number, min: number, max: number) =>
  typeof value === 'number' && Number.isFinite(value) ? Math.round(Math.max(min, Math.min(max, value))) : fallback
const knownWallpaper = (value: unknown): string =>
  typeof value === 'string' && (value === 'none' || value === 'custom' || WALLPAPER_IDS.includes(value)) ? value : 'none'
/** 只接受 data:image/* 的 dataURL，避免把任意字符串塞进 CSS url()。 */
const safeSource = (value: unknown): string =>
  typeof value === 'string' && /^data:image\/(png|jpeg|webp|avif);base64,[A-Za-z0-9+/=]+$/.test(value) ? value : ''

/** Accept only known fields and safe finite ranges, including restored browser storage. */
export function normalizeAppearance(input: unknown): AppearanceSettings {
  const p = input && typeof input === 'object' && !Array.isArray(input) ? input as Record<string, unknown> : {}
  const d = DEFAULT_APPEARANCE
  return {
    motion: p.motion === 'once' || p.motion === 'off' ? p.motion : 'always',
    decorationsEnabled: typeof p.decorationsEnabled === 'boolean' ? p.decorationsEnabled : d.decorationsEnabled,
    glassEnabled: typeof p.glassEnabled === 'boolean' ? p.glassEnabled : d.glassEnabled,
    material: p.material === 'liquid' ? 'liquid' : 'frosted',
    glassBlur: numeric(p.glassBlur, d.glassBlur, 0, 32),
    glassOpacity: numeric(p.glassOpacity, d.glassOpacity, 0, 100),
    glassSaturation: numeric(p.glassSaturation, d.glassSaturation, 90, 180),
    glowEnabled: typeof p.glowEnabled === 'boolean' ? p.glowEnabled : d.glowEnabled,
    glowStyle: p.glowStyle === 'vivid' ? 'vivid' : 'soft',
    glowIntensity: numeric(p.glowIntensity, d.glowIntensity, 0, 100),
    glowRadius: numeric(p.glowRadius, d.glowRadius, 4, 40),
    wallpaper: knownWallpaper(p.wallpaper),
    wallpaperSrc: safeSource(p.wallpaperSrc),
    wallpaperDim: numeric(p.wallpaperDim, d.wallpaperDim, 0, 100),
    wallpaperBlur: numeric(p.wallpaperBlur, d.wallpaperBlur, 0, 24),
    glassFx: typeof p.glassFx === 'boolean' ? p.glassFx : d.glassFx,
    glassSoftness: numeric(p.glassSoftness, d.glassSoftness, 0, 24),
    glassRefraction: numeric(p.glassRefraction, d.glassRefraction, 0, 100),
    glassDispersion: numeric(p.glassDispersion, d.glassDispersion, 0, 100),
    glassThickness: numeric(p.glassThickness, d.glassThickness, 6, 50),
    glassGrain: numeric(p.glassGrain, d.glassGrain, 0, 100),
  }
}
export function readAppearance(): AppearanceSettings {
  try { return normalizeAppearance(JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null')) }
  catch { return { ...DEFAULT_APPEARANCE } }
}

/** 预设与自定义图在 CSS 里是同一个 --wallpaper-image，只是来源不同。 */
function wallpaperImage(p: AppearanceSettings): string {
  if (p.wallpaper === 'custom') return p.wallpaperSrc ? `url("${p.wallpaperSrc}")` : 'none'
  const selected = wallpaperById(p.wallpaper)
  return (effectiveTheme.value === 'dark' ? selected?.darkCss : selected?.css) ?? 'none'
}

const state = ref<AppearanceSettings>(readAppearance())
export const appearance = readonly(state)
function applyAppearance(): void {
  if (typeof document === 'undefined') return
  const p = state.value, root = document.documentElement
  const power = p.glowEnabled ? p.glowIntensity / 100 : 0
  const vivid = p.glowStyle === 'vivid'
  const previousMotion = root.dataset.motion
  root.dataset.motion = p.motion
  if (previousMotion !== p.motion) {
    if (p.motion === 'off') document.getAnimations?.().forEach(animation => {
      // Finish native transitions and release WAAPI arrival transforms immediately.
      if (animation.effect?.getTiming().iterations !== Infinity) {
        try { animation.finish() } catch { /* An unresolved timeline can simply be cancelled. */ }
      }
      animation.cancel()
    })
    document.dispatchEvent(new Event('mh:motion-preference'))
  }
  root.dataset.material = p.glassEnabled ? p.material : 'solid'
  root.dataset.glow = p.glowEnabled ? 'on' : 'off'
  root.dataset.glowStyle = p.glowStyle
  const decorations = p.decorationsEnabled ? 'on' : 'off'
  if (root.dataset.decorations !== decorations) {
    root.dataset.decorations = decorations
    document.dispatchEvent(new Event('mh:decorations-preference'))
  }
  const hasWallpaper = p.wallpaper !== 'none' && wallpaperImage(p) !== 'none'
  if (hasWallpaper) root.dataset.wallpaper = p.wallpaper
  else delete root.dataset.wallpaper
  // Canvas 折射渲染接管时，卡片要让出底色和 backdrop-filter（见 appearance.css）。
  if (p.glassEnabled && p.glassFx) root.dataset.glassFx = ''
  else delete root.dataset.glassFx
  const values: Record<string, string> = {
    '--glass-blur': p.glassBlur + 'px', '--glass-opacity': p.glassOpacity + '%',
    '--glass-saturation': p.glassSaturation + '%', '--glow-power': String(power),
    '--glow-radius': p.glowRadius + 'px',
    '--glow-spot-opacity': (power * (vivid ? 40 : 20)).toFixed(2) + '%',
    '--glow-edge-opacity': (power * (vivid ? 24 : 10)).toFixed(2) + '%',
    '--glow-ambient-opacity': (power * (vivid ? 22 : 12)).toFixed(2) + '%',
    '--chart-glow-opacity': (power * (vivid ? .9 : .45)).toFixed(3),
    '--chart-glow-blur': (p.glowRadius * (vivid ? .28 : .2)).toFixed(2) + 'px',
    '--chart-fill-opacity': p.glowEnabled ? (.08 + power * .3).toFixed(3) : '.14',
    '--chart-ink-mix': (power * (vivid ? 50 : 0)).toFixed(2) + '%',
    '--wallpaper-image': hasWallpaper ? wallpaperImage(p) : 'none',
    '--wallpaper-blur': p.wallpaperBlur + 'px',
    '--wallpaper-brightness': (1 - p.wallpaperDim / 145).toFixed(3),
    // 压暗改用渐变遮罩（见 appearance.css）：壁纸层默认不带任何 filter，
    // 否则每个 backdrop-filter 元素做背后采样时都要重算一遍滤镜结果。
    '--wallpaper-dim-alpha': (p.wallpaperDim / 145).toFixed(3),
    '--wallpaper-filter': p.wallpaperBlur > 0 ? `blur(${p.wallpaperBlur}px)` : 'none',
  }
  for (const [key, value] of Object.entries(values)) root.style.setProperty(key, value)
}
watch(effectiveTheme, applyAppearance, { flush: 'sync' })
watch(state, () => {
  applyAppearance()
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(state.value)) }
  catch {
    // 自定义壁纸可能把这一条顶过配额；丢掉图片保留其余偏好，比整条设置丢失好。
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify({ ...state.value, wallpaper: 'none', wallpaperSrc: '' })) } catch { /* 内存态继续生效。 */ }
  }
}, { flush: 'sync' })

let initialized = false
export function initAppearance(): void {
  applyAppearance()
  if (initialized || typeof window === 'undefined') return
  initialized = true
  window.addEventListener('storage', event => {
    if (event.key !== STORAGE_KEY && event.key !== null) return
    // One immutable update avoids intermediate writes while a slider is dragged.
    const next = readAppearance()
    if (JSON.stringify(next) !== JSON.stringify(state.value)) state.value = next
  })
}
export function updateAppearance(patch: Partial<AppearanceSettings>): void {
  state.value = normalizeAppearance({ ...state.value, ...patch })
}
export function resetAppearance(): void { state.value = { ...DEFAULT_APPEARANCE } }
export function useAppearance() { return { appearance, updateAppearance, resetAppearance } }
