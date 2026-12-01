/** Cached liquid-glass material: continuous corners, circular lens dispersion,
 * directional bevel lighting and stable projection while scrolling. */
import { cornerField, CORNER_FIELD_SIZE, LIQUID_FRAGMENT_SHADER } from './glassMaterial'

export interface GlassTuning {
  /** 背景柔化，px。玻璃后面那层有多糊。 */
  softness: number
  /** 折射强度 0-100。边缘向下折多少。 */
  refraction: number
  /** 色散 0-100。R/G/B 分离采样量。 */
  dispersion: number
  /** 玻璃厚度 px。折射影响带宽。 */
  thickness: number
  /** 磨砂颗粒 0-100。 */
  grain: number
}

export const GLASS_DEFAULTS: Readonly<GlassTuning> = Object.freeze({
  softness: 6,
  refraction: 56,
  dispersion: 22,
  thickness: 26,
  grain: 14,
})

interface LayerMap {
  rw: number
  rh: number
  dx: Float32Array
  dy: Float32Array
  rim: Float32Array
  nx: Float32Array
  ny: Float32Array
  alpha: Uint8Array
  w: number
  h: number
  r: number
  sizeKey: string
}

interface Palette {
  bg: [number, number, number]
  brand: [number, number, number]
  cosmic: [number, number, number]
  tint: [number, number, number]
  dark: boolean
}

/* ------------------------------------------------------------------ */
/* 颜色：CSS 变量可能是 #hex、rgb()、color-mix()，统一交给浏览器解析成 rgb */
/* ------------------------------------------------------------------ */

let probe: HTMLElement | null = null

function getProbe(): HTMLElement {
  if (probe?.isConnected) return probe
  probe = document.createElement('div')
  probe.setAttribute('aria-hidden', 'true')
  probe.style.cssText =
    'position:absolute;left:-9999px;top:0;width:1px;height:1px;pointer-events:none;visibility:hidden'
  document.body.appendChild(probe)
  return probe
}

const FALLBACK: [number, number, number] = [128, 128, 128]

function readColor(name: string): [number, number, number] {
  const el = getProbe()
  el.style.backgroundColor = ''
  el.style.backgroundColor = `var(${name})`
  const value = getComputedStyle(el).backgroundColor
  const match = value.match(/rgba?\(([^)]+)\)/)
  if (!match) return FALLBACK
  const parts = match[1].split(',').map(Number)
  return [parts[0] || 0, parts[1] || 0, parts[2] || 0]
}

function readPalette(): Palette {
  const root = document.documentElement
  return {
    bg: readColor('--bg'),
    brand: readColor('--brand'),
    cosmic: readColor('--cosmic-light'),
    tint: readColor('--surface'),
    dark: root.dataset.theme === 'dark',
  }
}

/* ------------------------------------------------------------------ */
/* 背景色场：与 appearance.css 里 .shell 的 background-image 同构       */
/* ------------------------------------------------------------------ */

function softEllipse(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  rx: number,
  ry: number,
  color: [number, number, number],
  alpha: number,
): void {
  ctx.save()
  ctx.translate(cx, cy)
  ctx.scale(1, ry / rx)
  const gradient = ctx.createRadialGradient(0, 0, 0, 0, 0, rx)
  gradient.addColorStop(0, `rgba(${color[0]},${color[1]},${color[2]},${alpha})`)
  gradient.addColorStop(0.55, `rgba(${color[0]},${color[1]},${color[2]},${alpha * 0.32})`)
  gradient.addColorStop(1, `rgba(${color[0]},${color[1]},${color[2]},0)`)
  ctx.fillStyle = gradient
  ctx.beginPath()
  ctx.arc(0, 0, rx, 0, Math.PI * 2)
  ctx.fill()
  ctx.restore()
}

/** 把页面背景画到离屏画布上。有壁纸就交给壁纸的 painter，没有才退回主题光场。 */
function paintField(
  ctx: CanvasRenderingContext2D,
  w: number,
  h: number,
  pal: Palette,
  backdrop: ((c: CanvasRenderingContext2D, w: number, h: number) => void) | null,
): void {
  const backlight = pal.dark ? 0.28 : 0.22
  ctx.clearRect(0, 0, w, h)
  ctx.fillStyle = `rgb(${pal.bg[0]},${pal.bg[1]},${pal.bg[2]})`
  ctx.fillRect(0, 0, w, h)
  if (backdrop) {
    ctx.save()
    backdrop(ctx, w, h)
    ctx.restore()
    return
  }
  const far = Math.max(w, h) * 0.62
  softEllipse(ctx, w * 0.24, h * 0.12, far * 0.9, far * 0.62, pal.brand, backlight)
  softEllipse(ctx, w * 0.94, h * 0.62, far * 0.82, far * 0.58, pal.cosmic, backlight)
  // linear-gradient(125deg, transparent 24%, cosmic@9% 39%, transparent 53%)
  ctx.save()
  const band = ctx.createLinearGradient(w * 0.1, h * 1.0, w * 0.9, h * 0.0)
  band.addColorStop(0.24, `rgba(${pal.cosmic[0]},${pal.cosmic[1]},${pal.cosmic[2]},0)`)
  band.addColorStop(0.39, `rgba(${pal.cosmic[0]},${pal.cosmic[1]},${pal.cosmic[2]},0.09)`)
  band.addColorStop(0.53, `rgba(${pal.cosmic[0]},${pal.cosmic[1]},${pal.cosmic[2]},0)`)
  ctx.fillStyle = band
  ctx.fillRect(0, 0, w, h)
  ctx.restore()
}

/* ------------------------------------------------------------------ */
/* SDF：圆角矩形的折射位移场                                            */
/* ------------------------------------------------------------------ */

function buildMap(
  w: number,
  h: number,
  r: number,
  tuning: GlassTuning,
  resolution: number,
): LayerMap {
  const rw = Math.max(1, Math.round(w * resolution))
  const rh = Math.max(1, Math.round(h * resolution))
  const n = rw * rh
  const dx = new Float32Array(n)
  const dy = new Float32Array(n)
  const rim = new Float32Array(n)
  const nx = new Float32Array(n)
  const ny = new Float32Array(n)
  const alpha = new Uint8Array(n)
  const thickness = Math.max(2, tuning.thickness)
  const depth = tuning.refraction * 0.47
  const zoom = 1 / (1 + tuning.refraction * 0.00024)

  for (let y = 0; y < rh; y++) {
    const py = ((y + 0.5) * h) / rh - h / 2
    for (let x = 0; x < rw; x++) {
      const i = y * rw + x
      const px = ((x + 0.5) * w) / rw - w / 2
      const qx = Math.abs(px) - (w / 2 - r)
      const qy = Math.abs(py) - (h / 2 - r)
      const ox = Math.max(qx, 0)
      const oy = Math.max(qy, 0)
      const len = ox || oy ? Math.hypot(ox, oy) : 0
      const sd = len + Math.min(Math.max(qx, qy), 0) - r
      const inside = -sd
      if (inside < -0.5) continue
      alpha[i] = Math.round(Math.min(1, Math.max(0, inside + 0.5)) * 255)

      let ax: number
      let ay: number
      if (len > 0.001) {
        ax = (ox / len) * Math.sign(px)
        ay = (oy / len) * Math.sign(py)
      } else {
        ax = qx > qy ? Math.sign(px) : 0
        ay = qy >= qx ? Math.sign(py) : 0
      }
      const edge = Math.max(0, 1 - Math.max(0, inside) / thickness)
      const bend = depth * edge * edge * (0.88 + 0.12 * edge)
      dx[i] = px * (zoom - 1) - ax * bend
      dy[i] = py * (zoom - 1) - ay * bend
      rim[i] = edge * edge * edge
      nx[i] = ax
      ny[i] = ay
    }
  }
  return {
    rw,
    rh,
    dx,
    dy,
    rim,
    nx,
    ny,
    alpha,
    w,
    h,
    r,
    sizeKey: `${Math.round(w)}:${Math.round(h)}`,
  }
}

/* ------------------------------------------------------------------ */
/* 渲染器                                                              */
/* ------------------------------------------------------------------ */

/** One shared GPU projection keeps the same curved optics while moving and
 * stationary. The blurred wallpaper is uploaded only when its source changes;
 * scroll frames change the sampling origin, never the material or texture. */
class GlassGpu {
  private uploadedRevision = -1
  private locations = new Map<string, WebGLUniformLocation | null>()
  private maxSize: number
  private shapeTextures = new Map<string, WebGLTexture>()

  private constructor(
    private canvas: HTMLCanvasElement,
    private gl: WebGLRenderingContext,
    private program: WebGLProgram,
    private buffer: WebGLBuffer,
    private texture: WebGLTexture,
  ) {
    this.maxSize = gl.getParameter(gl.MAX_TEXTURE_SIZE) as number
  }

  static create(canvas: HTMLCanvasElement): GlassGpu | null {
    const gl = canvas.getContext('webgl', {
      alpha: true, antialias: false, depth: false, stencil: false,
      premultipliedAlpha: false, preserveDrawingBuffer: true,
    })
    if (!gl) return null
    try {
      const compile = (type: number, source: string): WebGLShader => {
        const shader = gl.createShader(type)
        if (!shader) throw new Error('Glass shader allocation failed')
        gl.shaderSource(shader, source)
        gl.compileShader(shader)
        if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
          const message = gl.getShaderInfoLog(shader) || 'Glass shader compilation failed'
          gl.deleteShader(shader)
          throw new Error(message)
        }
        return shader
      }
      const vertex = compile(gl.VERTEX_SHADER, [
        'attribute vec2 position;varying vec2 uv;',
        'void main(){uv=vec2(position.x*.5+.5,.5-position.y*.5);gl_Position=vec4(position,0.,1.);}',
      ].join('\n'))
      const fragment = compile(gl.FRAGMENT_SHADER, LIQUID_FRAGMENT_SHADER)
      const program = gl.createProgram()
      const buffer = gl.createBuffer()
      const texture = gl.createTexture()
      if (!program || !buffer || !texture) throw new Error('Glass GPU allocation failed')
      gl.attachShader(program, vertex); gl.attachShader(program, fragment)
      gl.linkProgram(program)
      gl.deleteShader(vertex); gl.deleteShader(fragment)
      if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error('Glass GPU linking failed')
      gl.useProgram(program)
      gl.bindBuffer(gl.ARRAY_BUFFER, buffer)
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1,1,-1,-1,1,-1,1,1,-1,1,1]), gl.STATIC_DRAW)
      const position = gl.getAttribLocation(program, 'position')
      gl.enableVertexAttribArray(position); gl.vertexAttribPointer(position, 2, gl.FLOAT, false, 0, 0)
      gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, texture)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR)
      gl.disable(gl.DEPTH_TEST); gl.disable(gl.BLEND); gl.enable(gl.SCISSOR_TEST)
      return new GlassGpu(canvas, gl, program, buffer, texture)
    } catch {
      gl.getExtension('WEBGL_lose_context')?.loseContext()
      return null
    }
  }

  private location(name: string): WebGLUniformLocation | null {
    if (!this.locations.has(name)) this.locations.set(name, this.gl.getUniformLocation(this.program, name))
    return this.locations.get(name) ?? null
  }

  paint(
    rect: DOMRect, radius: number,
    source: HTMLCanvasElement, sourceRevision: number, tuning: GlassTuning,
    tintColor: readonly [number, number, number], tint: number, reflection: number,
    light: readonly [number, number],
  ): boolean {
    const gl = this.gl, rw = this.canvas.width, rh = this.canvas.height
    if (gl.isContextLost() || Math.max(rw, rh, source.width, source.height) > this.maxSize) return false
    gl.viewport(0, 0, rw, rh); gl.scissor(0, 0, rw, rh)
    gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT)
    gl.useProgram(this.program); gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, this.texture)
    if (this.uploadedRevision !== sourceRevision) {
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, 0)
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, source)
      this.uploadedRevision = sourceRevision
    }
    const field = cornerField(rect.width, rect.height, radius)
    let shape = this.shapeTextures.get(field.key)
    if (!shape) {
      shape = gl.createTexture() ?? undefined
      if (!shape) return false
      gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, shape)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR)
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, CORNER_FIELD_SIZE, CORNER_FIELD_SIZE, 0, gl.RGBA, gl.UNSIGNED_BYTE, field.pixels)
      if (this.shapeTextures.size >= 24) {
        const oldest = this.shapeTextures.keys().next().value!
        gl.deleteTexture(this.shapeTextures.get(oldest)!); this.shapeTextures.delete(oldest)
      }
      this.shapeTextures.set(field.key, shape)
    } else {
      gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, shape)
    }
    gl.uniform1i(this.location('shapeField'), 1)
    gl.uniform1i(this.location('backdrop'), 0)
    gl.uniform2f(this.location('size'), rect.width, rect.height)
    gl.uniform2f(this.location('origin'), rect.left, rect.top)
    gl.uniform2f(this.location('viewport'), window.innerWidth, window.innerHeight)
    gl.uniform2f(this.location('light'), light[0], light[1])
    gl.uniform4f(this.location('optics'), tuning.refraction, tuning.dispersion, tuning.thickness, tuning.grain)
    gl.uniform3f(this.location('tintColor'), tintColor[0]/255, tintColor[1]/255, tintColor[2]/255)
    gl.uniform1f(this.location('radius'), radius)
    gl.uniform1f(this.location('tint'), tint); gl.uniform1f(this.location('reflection'), reflection)
    gl.drawArrays(gl.TRIANGLES, 0, 6)
    return true
  }

  dispose(): void {
    for (const texture of this.shapeTextures.values()) this.gl.deleteTexture(texture)
    this.shapeTextures.clear()
    this.gl.deleteTexture(this.texture)
    this.gl.deleteBuffer(this.buffer)
    this.gl.deleteProgram(this.program)
    this.gl.getExtension('WEBGL_lose_context')?.loseContext()
  }
}

const LIGHT: readonly [number, number] = [-0.55, -0.84]
const FLOATING_SURFACE = '.n-drawer,.n-dropdown-menu,.n-base-select-menu,.n-popover,.drawer-panel'

export class GlassFx {
  private tuning: GlassTuning = { ...GLASS_DEFAULTS }
  private selector = ''
  private observed = new Set<HTMLElement>()
  private canvases = new WeakMap<HTMLElement, HTMLCanvasElement>()
  private maps = new WeakMap<HTMLElement, LayerMap>()
  private images = new WeakMap<HTMLElement, ImageData>()
  private painted = new WeakMap<HTMLElement, string>()
  private revision = 0
  private palette: Palette | null = null
  private src: Uint8ClampedArray | null = null
  private sourceCanvas: HTMLCanvasElement | null = null
  private srcW = 0
  private srcH = 0
  private sourceKey = ''
  private resolution = 1
  private gpuSurfaces = new Map<HTMLCanvasElement, GlassGpu | null>()
  private sourceRevision = 0
  private radii = new WeakMap<HTMLElement, { key: string; radius: number }>()
  private scrolling = false
  private frame = 0
  private running = false
  private layer: HTMLCanvasElement | null = null
  private layerCtx: CanvasRenderingContext2D | null = null
  private tint = 0.52
  private saturation = 1.3
  private reflection = 1
  private light: readonly [number, number] = LIGHT
  private observer: ResizeObserver | null = null
  private mutations: MutationObserver | null = null
  private backdrop: ((ctx: CanvasRenderingContext2D, w: number, h: number) => void) | null = null

  /* ---------------- 生命周期 ---------------- */

  /** 目标集合按选择器实时解析：路由切换、KeepAlive 回场、动态加载都不用重新接线。 */
  start(selector: string): void {
    this.selector = selector
    this.running = true
    this.mount()
    if (!this.mutations && typeof MutationObserver === 'function') {
      this.mutations = new MutationObserver(records => {
        // Vue may remove appear classes without emitting transitionend. A popup
        // must repaint at its settled viewport position even without a scroll.
        const settledSurface = records.some(record => record.type === 'attributes' &&
          record.target instanceof HTMLElement && record.target.matches(FLOATING_SURFACE))
        // Ignore our canvas attributes, live text and unrelated control classes.
        if (settledSurface || records.some(record => [...record.addedNodes, ...record.removedNodes].some(node =>
          node instanceof HTMLElement && !node.classList.contains('mh-glass-fx') &&
          (node.matches(this.selector) || node.querySelector(this.selector)),
        ))) this.invalidate()
      })
      this.mutations.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] })
    }
    this.invalidate()
  }

  stop(): void {
    this.running = false
    if (this.frame) cancelAnimationFrame(this.frame)
    this.frame = 0
    this.observer?.disconnect()
    this.mutations?.disconnect()
    this.mutations = null
    for (const el of this.observed) {
      this.canvases.get(el)?.remove()
      delete el.dataset.glassReady
      delete el.dataset.glassMaterial
    }
    this.observed.clear()
    this.canvases = new WeakMap()
    this.maps = new WeakMap()
    this.images = new WeakMap()
    this.painted = new WeakMap()
    this.src = null
    this.sourceCanvas = null
    this.srcW = 0
    this.srcH = 0
    this.sourceKey = ''
    this.scrolling = false
    for (const gpu of this.gpuSurfaces.values()) gpu?.dispose()
    this.gpuSurfaces.clear()
    this.radii = new WeakMap()
    delete document.documentElement.dataset.glassScrolling
    this.layer?.remove()
    this.layer = null
    this.layerCtx = null
    this.selector = ''
  }

  /** Scroll only changes the sampling origin. Settling never queues a repaint. */
  setScrollMode(active: boolean): void {
    this.scrolling = active
    if (active) {
      document.documentElement.dataset.glassScrolling = ''
      this.invalidate()
    } else delete document.documentElement.dataset.glassScrolling
  }

  private collect(): HTMLElement[] {
    if (!this.selector) return []
    // Visible popups receive the bounded GPU slots before background cards.
    return [...document.querySelectorAll<HTMLElement>(this.selector)].sort((a,b) => Number(b.matches(FLOATING_SURFACE)) - Number(a.matches(FLOATING_SURFACE)))
  }

  /** 只有集合变化时才重连观察者；卡片尺寸变化同样要重绘。 */
  private syncObservers(targets: HTMLElement[]): void {
    this.observer ??= typeof ResizeObserver === 'function' ? new ResizeObserver(() => this.invalidate()) : null
    if (!this.observer) return
    const next = new Set(targets)
    let changed = next.size !== this.observed.size
    if (!changed) for (const el of next) if (!this.observed.has(el)) { changed = true; break }
    if (!changed) return
    this.observer.disconnect()
    for (const el of next) this.observer.observe(el)
    for (const el of this.observed) if (!next.has(el)) {
      const canvas = this.canvases.get(el)
      if (canvas) { this.gpuSurfaces.get(canvas)?.dispose(); this.gpuSurfaces.delete(canvas) }
      canvas?.remove()
      delete el.dataset.glassReady
      delete el.dataset.glassMaterial
    }
    this.observed = next
  }

  setTuning(patch: Partial<GlassTuning>): void {
    if ((Object.keys(patch) as (keyof GlassTuning)[]).every(key => this.tuning[key] === patch[key])) return
    this.tuning = { ...this.tuning, ...patch }
    this.maps = new WeakMap()
    this.revision++
    this.invalidate()
  }

  /** 主题/调色板变了，背景色场要重画。 */
  refreshPalette(): void {
    this.palette = null
    this.sourceKey = ''
    this.revision++
    this.invalidate()
  }

  setBackdrop(painter: ((ctx: CanvasRenderingContext2D, w: number, h: number) => void) | null): void {
    this.backdrop = painter
    this.palette = null
    this.sourceKey = ''
    this.revision++
    this.invalidate()
  }

  setLook(tint: number, saturation: number, reflection = 1): void {
    const nextTint = Math.max(0, Math.min(1, tint))
    const nextSaturation = Math.max(0.5, Math.min(2.2, saturation))
    const nextReflection = Math.max(0, Math.min(1, reflection))
    if (nextTint === this.tint && nextSaturation === this.saturation && nextReflection === this.reflection) return
    this.tint = nextTint
    this.saturation = nextSaturation
    this.reflection = nextReflection
    this.revision++
    this.invalidate()
  }

  setLight(x: number, y: number): void {
    const len = Math.hypot(x, y) || 1
    this.light = [x / len, y / len]
    this.revision++
    this.invalidate()
  }

  invalidate(): void {
    if (!this.running || this.frame) return
    this.frame = requestAnimationFrame(() => {
      this.frame = 0
      this.render()
    })
  }

  /* ---------------- 内部 ---------------- */

  private mount(): void {
    if (this.layer) return
    const canvas = document.createElement('canvas')
    canvas.className = 'mh-glass-fx'
    canvas.setAttribute('aria-hidden', 'true')
    canvas.style.cssText =
      'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:-1;border-radius:inherit'
    this.layer = canvas
    this.layerCtx = canvas.getContext('2d', { willReadFrequently: false })
  }

  private ensureCanvas(el: HTMLElement): HTMLCanvasElement | null {
    let canvas = this.canvases.get(el)
    if (canvas?.isConnected) return canvas
    this.mount()
    if (!this.layer) return null
    canvas = this.layer.cloneNode(false) as HTMLCanvasElement
    canvas.className = 'mh-glass-fx'
    canvas.setAttribute('aria-hidden', 'true')
    el.insertBefore(canvas, el.firstChild)
    this.canvases.set(el, canvas)
    return canvas
  }

  /** 把背景色场渲染成像素源，并按 softness 模糊一份。
   *
   * 关键：源只取决于「视口尺寸 + 柔化 + 背景内容」，与卡片位置无关。
   * 之前每次 render 都做两次全屏 getImageData + 一次 filter 模糊 —— 1920×1080
   * 就是每帧 200 万像素来回搬，滚动时必然掉帧。现在按 key 缓存，只在真变了才重建。
   */
  private buildSource(): void {
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5)
    const w = Math.max(1, Math.round(window.innerWidth * dpr))
    const h = Math.max(1, Math.round(window.innerHeight * dpr))
    if (!this.layerCtx) return
    const key = `${w}x${h}:${this.tuning.softness}`
    if (key === this.sourceKey && this.src) return

    if (w !== this.srcW || h !== this.srcH) {
      this.layer!.width = w
      this.layer!.height = h
      this.palette = null
      this.maps = new WeakMap()
    }
    if (!this.palette) this.palette = readPalette()
    this.sourceRevision++
    paintField(this.layerCtx, w, h, this.palette, this.backdrop)
    this.srcW = w
    this.srcH = h

    const sharp = this.layerCtx.getImageData(0, 0, w, h).data
    this.sourceCanvas = this.layer
    const blurPx = Math.round(this.tuning.softness * dpr)
    if (blurPx <= 0) {
      this.src = sharp
      this.sourceKey = key
      return
    }
    const soft = document.createElement('canvas')
    soft.width = w
    soft.height = h
    const sctx = soft.getContext('2d', { willReadFrequently: true })
    if (!sctx) {
      this.src = sharp
      this.sourceKey = key
      return
    }
    sctx.filter = `blur(${blurPx}px)`
    sctx.drawImage(this.layer!, 0, 0)
    sctx.filter = 'none'
    this.src = sctx.getImageData(0, 0, w, h).data
    this.sourceCanvas = soft
    this.sourceKey = key
  }

  private render(): void {
    if (!this.running) return
    const targets = this.collect()
    this.syncObservers(targets)
    if (!targets.length) {
      delete document.documentElement.dataset.glassScrolling
      return
    }
    // Sample at CSS-pixel resolution (up to the reference's 1.25x output),
    // independent of how many cards happen to be visible. Undersampling the
    // entire wallpaper to 0.78x made fine highlights and texture look cloudy.
    const visible = targets.map(el => ({ el, rect: el.getBoundingClientRect() })).filter(({ rect }) =>
      rect.width >= 4 && rect.height >= 4 && rect.bottom >= 0 && rect.top <= window.innerHeight &&
      rect.right >= 0 && rect.left <= window.innerWidth,
    )
    const next = Math.min(window.devicePixelRatio || 1, 1.5)
    if (next !== this.resolution) {
      this.resolution = next
      this.maps = new WeakMap()
    }
    this.buildSource()
    const src = this.src
    if (!src) return
    const palette = this.palette!
    const dpr = this.srcW / Math.max(1, window.innerWidth)
    const tint = this.tint
    const tintColor = palette.tint
    const lightX = this.light[0]
    const lightY = this.light[1]
    const dispersion = this.tuning.dispersion * 0.0028
    const grain = (this.tuning.grain / 100) * 26
    const maxX = this.srcW - 1
    const maxY = this.srcH - 1

    for (const { el, rect } of visible) {
      // Keep native glass during the short enter/leave transform. Sampling an
      // off-screen appear position produces an empty texture that can otherwise
      // stay marked ready until the user scrolls. Class removal queues one draw.
      if (el.matches(FLOATING_SURFACE) && [...el.classList].some(name => /-(?:enter|leave)-(?:from|active|to)$/.test(name))) {
        delete el.dataset.glassReady
        delete el.dataset.glassMaterial
        continue
      }
      let canvas = this.ensureCanvas(el)
      if (!canvas) continue
      const paintKey = `${this.revision}:${this.sourceKey}:${rect.left}:${rect.top}:${rect.width}:${rect.height}`
      if (this.painted.get(el) === paintKey && el.dataset.glassReady !== undefined) continue

      // Present directly on the card. Avoid forced GPU-to-2D synchronization
      // and a full material copy for every surface on every scrolling frame.
      let gpu = this.gpuSurfaces.get(canvas)
      if (gpu === undefined) {
        if (this.gpuSurfaces.size >= 8) {
          const visibleElements = new Set(visible.map(item => item.el))
          for (const [oldCanvas, oldGpu] of this.gpuSurfaces) {
            const host = oldCanvas.parentElement
            if (!host || !visibleElements.has(host) || (el.matches(FLOATING_SURFACE) && !host.matches(FLOATING_SURFACE))) {
              oldGpu?.dispose(); this.gpuSurfaces.delete(oldCanvas); oldCanvas.remove()
              if (host) { this.canvases.delete(host); delete host.dataset.glassReady; delete host.dataset.glassMaterial }
              break
            }
          }
        }
        // Bounded graphics contexts: remaining surfaces retain native material.
        if (this.gpuSurfaces.size >= 8) continue
        gpu = GlassGpu.create(canvas)
        this.gpuSurfaces.set(canvas, gpu)
      }
      if (gpu && this.sourceCanvas) {
        const key = rect.width + ':' + rect.height
        let shape = this.radii.get(el)
        if (!shape || shape.key !== key) {
          shape = { key, radius: Math.min(parseFloat(getComputedStyle(el).borderTopLeftRadius) || 16, rect.width/2, rect.height/2) }
          this.radii.set(el, shape)
        }
        const rw = Math.max(1, Math.round(rect.width*this.resolution))
        const rh = Math.max(1, Math.round(rect.height*this.resolution))
        if (canvas.width !== rw) canvas.width = rw
        if (canvas.height !== rh) canvas.height = rh
        if (gpu.paint(rect, shape.radius, this.sourceCanvas, this.sourceRevision,
          this.tuning, tintColor, tint, this.reflection, this.light)) {
          if (canvas.dataset.glassBackend !== 'webgl') canvas.dataset.glassBackend = 'webgl'
          if (canvas.dataset.glassMaterial !== 'lens-v2') canvas.dataset.glassMaterial = 'lens-v2'
          if (el.dataset.glassMaterial !== 'lens-v2') el.dataset.glassMaterial = 'lens-v2'
          this.painted.set(el, paintKey)
          if (!el.hasAttribute('data-glass-ready')) el.dataset.glassReady = ''
          continue
        }
        // A lost/oversized context gets a fresh fallback surface, never mixed
        // context types on one canvas. Retire its resources before replacement.
        gpu.dispose(); this.gpuSurfaces.delete(canvas); canvas.remove(); this.canvases.delete(el)
        canvas = this.ensureCanvas(el)
        if (!canvas) continue
        this.gpuSurfaces.set(canvas, null)
      }
      canvas.dataset.glassBackend = '2d'
      delete el.dataset.glassMaterial
      // getComputedStyle 会强制样式重算，只在尺寸真的变了时才读圆角。
      const sizeKey = `${Math.round(rect.width)}:${Math.round(rect.height)}`
      let map = this.maps.get(el)
      if (!map || map.sizeKey !== sizeKey) {
        const radius = Math.min(
          parseFloat(getComputedStyle(el).borderTopLeftRadius) || 16,
          rect.width / 2,
          rect.height / 2,
        )
        map = buildMap(rect.width, rect.height, radius, this.tuning, this.resolution)
        this.maps.set(el, map)
      }
      if (canvas.width !== map.rw || canvas.height !== map.rh) {
        canvas.width = map.rw
        canvas.height = map.rh
      }
      const ctx = canvas.getContext('2d')
      if (!ctx) continue
      let image = this.images.get(el)
      if (!image || image.width !== map.rw || image.height !== map.rh) {
        image = ctx.createImageData(map.rw, map.rh)
        this.images.set(el, image)
      }
      const dest = image.data
      dest.fill(0)
      const ox = rect.left * dpr
      const oy = rect.top * dpr
      const stepX = (rect.width / map.rw) * dpr
      const stepY = (rect.height / map.rh) * dpr
      const { dx: dxs, dy: dys, rim: rims, nx: nxs, ny: nys, alpha: as } = map

      let i = 0
      for (let y = 0; y < map.rh; y++) {
        const by = oy + (y + 0.5) * stepY
        for (let x = 0; x < map.rw; x++, i++) {
          const a = as[i]
          if (!a) continue
          const o = i * 4
          const bx = ox + (x + 0.5) * stepX
          if (bx < 0 || bx >= this.srcW || by < 0 || by >= this.srcH) continue
          const dxv = dxs[i] * dpr
          const dyv = dys[i] * dpr
          let gx = bx + dxv
          let gy = by + dyv
          const rx = gx + dxv * dispersion
          const ry = gy + dyv * dispersion
          const bpx = gx - dxv * dispersion
          const bpy = gy - dyv * dispersion
          gx = gx < 0 ? 0 : gx > maxX ? maxX : gx | 0
          gy = gy < 0 ? 0 : gy > maxY ? maxY : gy | 0
          const rix = rx < 0 ? 0 : rx > maxX ? maxX : rx | 0
          const riy = ry < 0 ? 0 : ry > maxY ? maxY : ry | 0
          const bix = bpx < 0 ? 0 : bpx > maxX ? maxX : bpx | 0
          const biy = bpy < 0 ? 0 : bpy > maxY ? maxY : bpy | 0
          const lighting = nxs[i] * lightX + nys[i] * lightY
          const spec = rims[i] * ((lighting > 0 ? lighting : 0) * 38 + 3)
          // 三通道分别从三个偏移取色 = 色散
          let r = src[(riy * this.srcW + rix) * 4] + spec
          let g = src[(gy * this.srcW + gx) * 4 + 1] + spec
          let b = src[(biy * this.srcW + bix) * 4 + 2] + spec
          // 饱和度交给 CSS 的 filter: saturate()（GPU 合成，不进这个热循环）；
          // 这里只做与 surface 的 lerp，保证玻璃有个底色的「面」。
          r += (tintColor[0] - r) * tint
          g += (tintColor[1] - g) * tint
          b += (tintColor[2] - b) * tint
          // 磨砂颗粒：整数位混合哈希，避免取模那种在小尺寸下排出斜纹
          if (grain) {
            let h = (x * 374761393 + y * 668265263) | 0
            h = ((h ^ (h >>> 13)) * 1274126177) | 0
            const n = (((h ^ (h >>> 16)) >>> 0) % 1024) / 1024 - 0.5
            r += n * grain
            g += n * grain
            b += n * grain
          }
          dest[o] = r < 0 ? 0 : r > 255 ? 255 : r
          dest[o + 1] = g < 0 ? 0 : g > 255 ? 255 : g
          dest[o + 2] = b < 0 ? 0 : b > 255 ? 255 : b
          // Cache the transmitted wallpaper and curved refraction together,
          // matching the reference without running a second live backdrop blur.
          dest[o + 3] = a
        }
      }
      ctx.putImageData(image, 0, 0)
      this.paintReflection(ctx, map.rw, map.rh)
      this.painted.set(el, paintKey)
      el.dataset.glassReady = ''
    }
    if (!this.scrolling) delete document.documentElement.dataset.glassScrolling
  }

  private paintReflection(ctx: CanvasRenderingContext2D, w: number, h: number): void {
    ctx.globalCompositeOperation = 'source-atop'
    ctx.globalAlpha = this.reflection
    const sheen = ctx.createLinearGradient(0, 0, w, h)
    sheen.addColorStop(0, '#ffffff2e')
    sheen.addColorStop(0.38, '#ffffff06')
    sheen.addColorStop(0.68, '#ffffff05')
    sheen.addColorStop(1, '#ffffff1d')
    ctx.fillStyle = sheen
    ctx.fillRect(0, 0, w, h)
    ctx.globalCompositeOperation = 'source-over'
    ctx.globalAlpha = 1
  }

  /** 给 ThemeStudio 的预览用：强制重画一次。 */
  renderNow(): void {
    if (this.frame) {
      cancelAnimationFrame(this.frame)
      this.frame = 0
    }
    this.render()
  }
}
