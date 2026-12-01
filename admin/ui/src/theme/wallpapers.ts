/** Static SVG wallpapers. CSS and refraction sample the exact same vector asset. */
import silkLight from './wallpapers/silk-light.svg?raw'
import silkDark from './wallpapers/silk-dark.svg?raw'
import auroraLight from './wallpapers/aurora-light.svg?raw'
import auroraDark from './wallpapers/aurora-dark.svg?raw'
import graphiteLight from './wallpapers/graphite-light.svg?raw'
import graphiteDark from './wallpapers/graphite-dark.svg?raw'
import duskLight from './wallpapers/dusk-light.svg?raw'
import duskDark from './wallpapers/dusk-dark.svg?raw'
import irisLight from './wallpapers/iris-light.svg?raw'
import irisDark from './wallpapers/iris-dark.svg?raw'
import blueprintLight from './wallpapers/blueprint-light.svg?raw'
import blueprintDark from './wallpapers/blueprint-dark.svg?raw'

export type Painter = (ctx: CanvasRenderingContext2D, w: number, h: number) => void
export interface WallpaperPreset {
  id: string
  zh: string
  en: string
  css: string
  darkCss: string
  swatch: string
  dim: number
  sources: Readonly<{ light: string; dark: string }>
  paint: Painter
}

const imageCache = new Map<string, HTMLImageElement>()

function imageFor(src: string, onReady?: () => void): HTMLImageElement {
  let image = imageCache.get(src)
  const fresh = !image
  if (!image) {
    image = new Image()
    image.decoding = 'async'
    imageCache.set(src, image)
  }
  if (onReady) {
    if (image.complete && image.naturalWidth) queueMicrotask(onReady)
    else image.addEventListener('load', onReady, { once: true })
  }
  if (fresh) image.src = src
  return image
}

function paintCover(image: HTMLImageElement, ctx: CanvasRenderingContext2D, w: number, h: number): void {
  if (!image.complete || !image.naturalWidth) return
  const scale = Math.max(w / image.naturalWidth, h / image.naturalHeight)
  const width = image.naturalWidth * scale, height = image.naturalHeight * scale
  ctx.drawImage(image, (w - width) / 2, (h - height) / 2, width, height)
}

function preset(id: string, zh: string, en: string, swatch: string, lightSvg: string, darkSvg: string): WallpaperPreset {
  const sources = Object.freeze({
    light: `data:image/svg+xml,${encodeURIComponent(lightSvg)}`,
    dark: `data:image/svg+xml,${encodeURIComponent(darkSvg)}`,
  })
  return {
    id, zh, en, swatch, dim: 0, sources,
    css: `url("${sources.light}")`, darkCss: `url("${sources.dark}")`,
    paint: (ctx, w, h) => {
      const dark = typeof document !== 'undefined' && document.documentElement.dataset.theme === 'dark'
      paintCover(imageFor(dark ? sources.dark : sources.light), ctx, w, h)
    },
  }
}

// Retain the four saved IDs while replacing their artwork; add two new families.
export const WALLPAPERS: readonly WallpaperPreset[] = Object.freeze([
  preset('silk', '雾瓷', 'Porcelain', '#90aec5', silkLight, silkDark),
  preset('aurora', '潮汐', 'Tide', '#659b9e', auroraLight, auroraDark),
  preset('graphite', '银轨', 'Orbit', '#8192a6', graphiteLight, graphiteDark),
  preset('dusk', '砂丘', 'Dune', '#afa18d', duskLight, duskDark),
  preset('iris', '鸢尾', 'Iris', '#a195c2', irisLight, irisDark),
  preset('blueprint', '蓝图', 'Blueprint', '#7196b9', blueprintLight, blueprintDark),
])
export const WALLPAPER_IDS = WALLPAPERS.map(preset => preset.id)
export function wallpaperById(id: string): WallpaperPreset | undefined {
  return WALLPAPERS.find(preset => preset.id === id)
}

export function createBackdrop(settings: { wallpaper: string; wallpaperSrc: string }, onReady?: () => void): Painter | null {
  if (settings.wallpaper === 'custom' && settings.wallpaperSrc) {
    const image = imageFor(settings.wallpaperSrc, onReady)
    return (ctx, w, h) => paintCover(image, ctx, w, h)
  }
  const selected = wallpaperById(settings.wallpaper)
  if (!selected) return null
  // Decode both themes once. Switching themes needs no vector redraw per frame.
  imageFor(selected.sources.light, onReady)
  imageFor(selected.sources.dark, onReady)
  return selected.paint
}

/** 最长边压到 maxEdge，再按 quality 编码。返回 dataURL。 */
export async function readWallpaperFile(file: File, maxEdge = 1920, quality = 0.82): Promise<string> {
  if (!file.type.startsWith('image/')) throw new Error('not-an-image')
  const bitmap = await createImageBitmap(file)
  try {
    const scale = Math.min(1, maxEdge / Math.max(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    const ctx = canvas.getContext('2d')
    if (!ctx) throw new Error('no-canvas')
    ctx.imageSmoothingQuality = 'high'
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    return canvas.toDataURL('image/jpeg', quality)
  } finally {
    bitmap.close?.()
  }
}
