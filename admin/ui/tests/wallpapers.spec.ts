import { beforeEach, describe, expect, it } from 'vitest'
import { WALLPAPERS, WALLPAPER_IDS, wallpaperById, createBackdrop } from '@/theme/wallpapers'
import { initAppearance, normalizeAppearance, resetAppearance, updateAppearance } from '@/theme/useAppearance'
import { initTheme, useTheme } from '@/theme/useTheme'

beforeEach(() => { useTheme().setMode('light'); initTheme(); resetAppearance(); initAppearance() })

describe('Static SVG wallpaper families', () => {
  it('offers six distinct families while preserving all saved IDs', () => {
    expect(WALLPAPERS).toHaveLength(6)
    expect(new Set(WALLPAPER_IDS).size).toBe(6)
    for (const id of ['dusk', 'aurora', 'silk', 'graphite']) expect(WALLPAPER_IDS).toContain(id)
    expect(WALLPAPERS.map(p => p.zh)).toEqual(['雾瓷', '潮汐', '银轨', '砂丘', '鸢尾', '蓝图'])
  })
  it('provides a separate native SVG for each light and dark variant', () => {
    const variants = WALLPAPERS.flatMap(p => [p.sources.light, p.sources.dark])
    expect(new Set(variants).size).toBe(12)
    for (const uri of variants) {
      expect(uri.startsWith('data:image/svg+xml,')).toBe(true)
      const svg = decodeURIComponent(uri.slice(uri.indexOf(',') + 1))
      expect(svg).toContain('viewBox="0 0 1600 1000"')
      expect(svg).not.toMatch(/<(?:animate|filter|script|foreignObject|image)\b/i)
      expect(svg).not.toMatch(/(?:href|src)\s*=/i)
    }
  })
  it('uses the same SVG source for CSS transmission and canvas sampling', () => {
    for (const p of WALLPAPERS) {
      expect(p.css).toBe(`url("${p.sources.light}")`)
      expect(p.darkCss).toBe(`url("${p.sources.dark}")`)
      expect(typeof p.paint).toBe('function')
    }
  })
  it('does not add default dimming to the designed artwork', () => {
    expect(WALLPAPERS.every(p => p.dim === 0)).toBe(true)
  })
  it('accepts both new and legacy IDs from saved appearance settings', () => {
    for (const id of WALLPAPER_IDS) expect(normalizeAppearance({ wallpaper: id }).wallpaper).toBe(id)
    expect(normalizeAppearance({ wallpaper: 'unknown' }).wallpaper).toBe('none')
  })
  it('switches wallpaper artwork with the effective theme', () => {
    updateAppearance({ wallpaper: 'iris', wallpaperDim: 0 })
    expect(document.documentElement.style.getPropertyValue('--wallpaper-image')).toBe(wallpaperById('iris')!.css)
    useTheme().setMode('dark')
    expect(document.documentElement.style.getPropertyValue('--wallpaper-image')).toBe(wallpaperById('iris')!.darkCss)
    useTheme().setMode('light')
    expect(document.documentElement.style.getPropertyValue('--wallpaper-image')).toBe(wallpaperById('iris')!.css)
  })
  it('keeps a custom image through theme changes', () => {
    const src = 'data:image/png;base64,aGVsbG8='
    updateAppearance({ wallpaper: 'custom', wallpaperSrc: src })
    const before = document.documentElement.style.getPropertyValue('--wallpaper-image')
    useTheme().setMode('dark')
    expect(document.documentElement.style.getPropertyValue('--wallpaper-image')).toBe(before)
    expect(before).toBe(`url("${src}")`)
  })
  it('leaves no selected wallpaper or painter for none and unknown IDs', () => {
    expect(wallpaperById('none')).toBeUndefined()
    expect(createBackdrop({ wallpaper: 'none', wallpaperSrc: '' })).toBeNull()
    expect(createBackdrop({ wallpaper: 'unknown', wallpaperSrc: '' })).toBeNull()
    updateAppearance({ wallpaper: 'none' })
    expect(document.documentElement.dataset.wallpaper).toBeUndefined()
    expect(document.documentElement.style.getPropertyValue('--wallpaper-image')).toBe('none')
  })
})
