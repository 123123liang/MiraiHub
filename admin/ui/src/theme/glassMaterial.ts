/**
 * Liquid material adapter for the existing Vue surfaces.
 * G2 geometry, circleMap lens and seven-path spectral weights follow
 * martin65536/liquid-glass-webgl / Kyant AndroidLiquidGlass (AGPL-3.0).
 * Corner distance/normal fields are cached; scrolling changes only the origin.
 */
import { ContinuousCurvatureRoundedRectangleCornerBuilder } from './glassShape'

export const CORNER_FIELD_SIZE = 96
const fields = new Map<string, Uint8Array>()
const builder = new ContinuousCurvatureRoundedRectangleCornerBuilder()

export function cornerField(width: number, height: number, radius: number): { key: string; pixels: Uint8Array } {
  const r = Math.max(1, radius)
  const tw = Math.max(0, Math.min(1, (width / 2 - r) / r))
  const th = Math.max(0, Math.min(1, (height / 2 - r) / r))
  const key = `${tw.toFixed(3)}:${th.toFixed(3)}`
  const cached = fields.get(key)
  if (cached) return { key, pixels: cached }
  const p = builder.getCornerBezierPoints(tw, th)
  // Distances are measured from the outer right/top edges, in radius units.
  const points: number[][] = [[2, 0], [1-p[0], p[1]]]
  for (const start of [0, 6, 12]) {
    for (let step = 1; step <= 24; step++) {
      const t = step/24, s = 1-t
      const x = s*s*s*p[start]+3*s*s*t*p[start+2]+3*s*t*t*p[start+4]+t*t*t*p[start+6]
      const y = s*s*s*p[start+1]+3*s*s*t*p[start+3]+3*s*t*t*p[start+5]+t*t*t*p[start+7]
      points.push([1-x, y])
    }
  }
  points.push([0, 2])
  const pixels = new Uint8Array(CORNER_FIELD_SIZE*CORNER_FIELD_SIZE*4)
  for (let y = 0; y < CORNER_FIELD_SIZE; y++) for (let x = 0; x < CORNER_FIELD_SIZE; x++) {
    const px = (x+.5)*2/CORNER_FIELD_SIZE, py = (y+.5)*2/CORNER_FIELD_SIZE
    let best = Infinity, distance = 0, nx = 0, ny = -1
    for (let j = 1; j < points.length; j++) {
      const [ax,ay] = points[j-1], [bx,by] = points[j]
      const dx=bx-ax, dy=by-ay, length2=dx*dx+dy*dy
      if (length2 < 1e-12) continue
      const t=Math.max(0,Math.min(1,((px-ax)*dx+(py-ay)*dy)/length2))
      const ex=px-ax-t*dx, ey=py-ay-t*dy, d2=ex*ex+ey*ey
      if (d2 < best) {
        best=d2
        const inv=1/Math.sqrt(length2); nx=-dy*inv; ny=dx*inv
        distance=Math.sqrt(d2)*(ex*nx+ey*ny < 0 ? -1 : 1)
      }
    }
    const i=(y*CORNER_FIELD_SIZE+x)*4
    pixels[i]=Math.round(Math.max(0,Math.min(1,.5+distance/4))*255)
    pixels[i+1]=Math.round((nx*.5+.5)*255)
    pixels[i+2]=Math.round((ny*.5+.5)*255)
    pixels[i+3]=255
  }
  // Bounded cache also handles resizing narrow cards without growing forever.
  if (fields.size >= 24) fields.delete(fields.keys().next().value!)
  fields.set(key,pixels)
  return {key,pixels}
}

export const LIQUID_FRAGMENT_SHADER = `
precision highp float;
varying vec2 uv;
uniform sampler2D backdrop, shapeField;
uniform vec2 size, origin, viewport, light;
uniform vec4 optics;
uniform vec3 tintColor;
uniform float radius, tint, reflection;
vec2 sampleUV(vec2 p) { return clamp(p/viewport,vec2(0.),vec2(1.)); }
vec3 sampleScene(vec2 p) { return texture2D(backdrop,sampleUV(p)).rgb; }
float circleMap(float x) { return 1.-sqrt(max(0.,1.-x*x)); }
void main() {
  vec2 base=origin+uv*size;
  if(base.x<0. || base.y<0. || base.x>=viewport.x || base.y>=viewport.y) { gl_FragColor=vec4(0.); return; }
  vec2 p=(uv-.5)*size, edgeDistance=size*.5-abs(p);
  float sd=-min(edgeDistance.x,edgeDistance.y);
  vec2 normal=edgeDistance.x<edgeDistance.y?vec2(sign(p.x),0.):vec2(0.,sign(p.y));
  if(radius>.5 && max(edgeDistance.x,edgeDistance.y)<radius*2.) {
    vec4 field=texture2D(shapeField,clamp(edgeDistance/(radius*2.),vec2(.5/96.),vec2(1.-.5/96.)));
    sd=(field.r-.5)*4.*radius;
    normal=normalize(-(field.gb*2.-1.)*sign(p));
  }
  float coverage=1.-smoothstep(-.45,.45,sd);
  if(coverage<=.001) discard;
  float inside=max(0.,-sd), height=max(2.,optics.z);
  // The clear interior has no lens/bevel contribution. Skip all optical
  // arithmetic there; most of a large account panel is this single sample.
  if(inside>=max(height,18.)) {
    vec3 clear=mix(sampleScene(base),tintColor,tint);
    if(optics.w>.01) {
      vec2 pixel=floor(uv*size);
      float noise=fract(sin(dot(pixel,vec2(12.9898,78.233)))*43758.5453)-.5;
      clear+=noise*(optics.w/100.)*14./255.;
    }
    gl_FragColor=vec4(clamp(clear,0.,1.),coverage);
    return;
  }
  float lens=circleMap(clamp(1.-inside/height,0.,1.));
  // Original lens direction and circular profile, clear/undistorted interior.
  vec2 offset=normal*lens*optics.x*.46;
  vec2 sampleAt=base+offset;
  vec3 rgb;
  if(lens>.0001 && optics.y>.01) {
    float spectral=optics.y/100.*(p.x*p.y)/max(1.,size.x*size.y*.25);
    vec2 spread=offset*spectral;
    vec3 red=sampleScene(sampleAt+spread);
    vec3 orange=sampleScene(sampleAt+spread*(2./3.));
    vec3 yellow=sampleScene(sampleAt+spread/3.);
    vec3 green=sampleScene(sampleAt);
    vec3 cyan=sampleScene(sampleAt-spread/3.);
    vec3 blue=sampleScene(sampleAt-spread*(2./3.));
    vec3 purple=sampleScene(sampleAt-spread);
    rgb=vec3((red.r+orange.r+yellow.r)/3.5+purple.r/7.,
      orange.g/7.+(yellow.g+green.g+cyan.g)/3.5,
      (cyan.b+blue.b+purple.b)/3.);
  } else rgb=sampleScene(sampleAt);
  rgb=mix(rgb,tintColor,tint);
  // Directional ambient bevel plus a tight specular rim. No full-face white veil.
  float direction=dot(normal,light);
  float rim=exp(-inside*inside/2.8);
  float ambient=exp(-inside*inside/32.)*pow(abs(direction),1.4)*reflection;
  rgb*=1.-ambient*max(-direction,0.)*.13;
  rgb+=vec3(rim*(.10+.46*max(direction,0.))*reflection);
  rgb+=vec3(ambient*max(direction,0.)*.035);
  if(optics.w>.01) {
    vec2 pixel=floor(uv*size);
    float noise=fract(sin(dot(pixel,vec2(12.9898,78.233)))*43758.5453)-.5;
    rgb+=noise*(optics.w/100.)*14./255.;
  }
  gl_FragColor=vec4(clamp(rgb,0.,1.),coverage);
}
`
