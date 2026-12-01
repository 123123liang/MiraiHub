/**
 * Small, event-driven two-layer bottom-tab material.
 * Reference: liquid-glass-webgl/catalog/build-bottom-tabs.ts (cached source manifest).
 * The 64px container samples the wallpaper; the 56px travelling lens samples that
 * container plus the icon/text alpha layer, with the reference blue content tint.
 */
import { createBackdrop, type Painter } from './wallpapers'
import type { AppearanceSettings } from './useAppearance'
import { TabFluidMotion } from './tabFluidMotion'

const PAD = 24
const VERTEX = `attribute vec2 position;varying vec2 uv;void main(){uv=vec2(position.x*.5+.5,.5-position.y*.5);gl_Position=vec4(position,0.,1.);}`
const FRAGMENT = `
precision highp float;
varying vec2 uv;
uniform sampler2D wallpaper,glyphs,baseScene;
uniform vec2 extent;
uniform vec4 flow;
uniform float barWidth,selected,press,dark,strength,thickness,dispersion,tint,saturation,pixelRatio;
vec3 ink(){return mix(vec3(.055,.07,.085),vec3(1.),dark);}
vec3 accent(){return mix(vec3(0.,.5333,1.),vec3(0.,.5686,1.),dark);}
float shape(vec2 p,vec2 center,vec2 size,out vec2 normal){
 float r=min(size.x,size.y)*.5;vec2 v=p-center,q=abs(v)-(size*.5-r),z=max(q,0.);
 normal=length(z)>.0001?normalize(z)*sign(v):(q.x>q.y?vec2(sign(v.x),0.):vec2(0.,sign(v.y)));
 return length(z)+min(max(q.x,q.y),0.)-r;
}
float cover(float sd){return 1.-smoothstep(-.6/pixelRatio,.6/pixelRatio,sd);}
float circleMap(float x){return 1.-sqrt(max(0.,1.-x*x));}
vec3 backdrop(vec2 p){return texture2D(wallpaper,clamp((p+${PAD}.)/extent,vec2(0.),vec2(1.))).rgb;}
vec3 container(vec2 p){
 vec2 n;float sd=shape(p,vec2(barWidth*.5,32.),vec2(barWidth,64.),n),inside=max(0.,-sd);
 float lens=circleMap(clamp(1.-inside/max(2.,24.*thickness),0.,1.));
 vec3 color=backdrop(p-n*lens*24.*strength);
 float luma=dot(color,vec3(.2126,.7152,.0722));color=mix(vec3(luma),color,saturation);
 color=mix(color,mix(vec3(.98),vec3(.0706),dark),tint);
 float light=dot(n,normalize(vec2(-1.,-1.))),rim=exp(-inside*inside/1.3);
 color+=vec3(rim*(.11+.48*max(light,0.)));
 color*=1.-exp(-inside/5.)*.08*max(-light,0.);
 return clamp(color,0.,1.);
}
vec3 scene(vec2 p,float selectedInk){
 vec2 st=clamp((p+${PAD}.)/extent,vec2(0.),vec2(1.));
 // The static container optics are baked once; FBO texture coordinates are Y-up.
 vec3 color=texture2D(baseScene,vec2(st.x,1.-st.y)).rgb;
 float glyph=texture2D(glyphs,st).a;
 glyph=mix(glyph,min(1.,glyph*1.4),selectedInk);
 return mix(color,mix(ink(),accent(),selectedInk),glyph);
}
vec4 over(vec4 front,vec4 back){float a=front.a+back.a*(1.-front.a);return vec4((front.rgb*front.a+back.rgb*back.a*(1.-front.a))/max(a,.0001),a);}
// Smoothly connected front/trailing lobes; motion also bends the surface normal.
float fluidShape(vec2 p,vec2 center,vec2 baseScale,float cell,out vec2 normal){
 if(flow.w<.00001)return shape(center+(p-center)/baseScale,center,vec2(cell,56.),normal);
 vec2 scale=baseScale*vec2(1.+.10*flow.z,1.-.085*flow.z);
 vec2 local=center+(p-center)/scale;
 float u=(local.x-center.x)/max(cell,1.);
 local.y-=flow.y*(1.5*sin(u*3.14159265)+.10*(local.x-center.x));
 vec2 headNormal,tailNormal;
 float head=shape(local,center,vec2(cell,56.),headNormal);
 vec2 tailCenter=center-vec2(flow.x*cell,flow.y*1.8);
 float tail=shape(local,tailCenter,vec2(cell*(1.-.20*flow.w),56.*(1.-.18*flow.w)),tailNormal);
 float k=max(.001,9.*flow.w),h=clamp(.5+.5*(tail-head)/k,0.,1.);
 vec2 blended=mix(tailNormal,headNormal,h);blended/=max(length(blended),.0001);
 float slope=flow.y*(1.5*3.14159265/max(cell,1.)*cos(u*3.14159265)+.10);
 normal=vec2(blended.x-slope*blended.y,blended.y)/scale;normal/=max(length(normal),.0001);
 return mix(tail,head,h)-k*h*(1.-h);
}
void main(){
 vec2 p=uv*extent-${PAD}.,n;
 float sd=shape(p,vec2(barWidth*.5,32.),vec2(barWidth,64.),n),body=cover(sd);
#ifdef CACHE_PASS
 gl_FragColor=vec4(mix(backdrop(p),container(p),body),1.);
#else
 float shadow=exp(-pow(max(sd,0.),2.)/90.)*.12*(1.-body);
 vec4 result=over(vec4(scene(p,0.),body),vec4(0.,0.,0.,shadow));
 float cell=(barWidth-8.)/4.;vec2 center=vec2(4.+cell*(selected+.5),32.);
 vec2 scale=vec2(1.02+.13*press,1.035+.165*press),ln;
 float ls=fluidShape(p,center,scale,cell,ln),a=cover(ls);
 float liftShadow=exp(-pow(max(ls,0.),2.)/30.)*.1*(.35+.65*press)*(1.-a);
 result=over(vec4(0.,0.,0.,liftShadow),result);
 if(a>.001){
  float inside=max(0.,-ls),lens=circleMap(clamp(1.-inside/max(2.,10.*thickness*(1.+.25*flow.w)),0.,1.));
  vec2 q=center+(p-center)/(1.+(.045+.135*press+.035*flow.w)*strength)-ln*lens*14.*strength*(1.+.18*flow.w);
  q+=vec2(flow.x*cell*.12,flow.y*2.)*lens*strength;
  vec2 spread=ln*lens*dispersion;
  vec3 red=scene(q+spread,1.),green=scene(q,1.),blue=scene(q-spread,1.);
  vec3 color=vec3(red.r,green.g,blue.b);
  float light=dot(ln,normalize(vec2(-1.+flow.y*.35,-1.))),rim=exp(-inside*inside/1.15);
  color+=vec3(rim*(.23+.64*max(light,0.))*(.58+.42*press));
  color*=1.-exp(-inside/4.)*.11*max(-light,0.);
  color=mix(color,mix(vec3(0.),vec3(1.),dark),.035*(1.-press));
  result=over(vec4(clamp(color,0.,1.),a),result);
 }
 gl_FragColor=result;
#endif
}`

function imageFromSvg(svg: SVGElement): Promise<HTMLImageElement> {
  const copy=svg.cloneNode(true) as SVGElement
  copy.setAttribute('xmlns','http://www.w3.org/2000/svg')
  copy.setAttribute('style','color:white;stroke:white;opacity:1')
  copy.setAttribute('stroke-width','1.8')
  return new Promise((resolve,reject)=>{
    const image=new Image();image.onload=()=>resolve(image);image.onerror=reject
    image.src='data:image/svg+xml,'+encodeURIComponent(new XMLSerializer().serializeToString(copy))
  })
}

export class MobileTabGlass {
  static create(host: HTMLElement): MobileTabGlass | null {
    const canvas=document.createElement('canvas')
    let gl: WebGLRenderingContext | null=null
    try { gl=canvas.getContext('webgl',{alpha:true,premultipliedAlpha:false,antialias:false,depth:false,stencil:false,preserveDrawingBuffer:false}) }
    catch { return null }
    if(!gl){host.dataset.liquidTabsFallback='unavailable';return null}
    try {const result=new MobileTabGlass(host,canvas,gl);delete host.dataset.liquidTabsFallback;return result}
    catch(error) {host.dataset.liquidTabsFallback=String(error).slice(0,240);gl.getExtension('WEBGL_lose_context')?.loseContext();return null }
  }
  private program!:WebGLProgram
  private baseProgram!:WebGLProgram
  private buffer!:WebGLBuffer
  private textures:WebGLTexture[]=[]
  private baseTexture!:WebGLTexture
  private framebuffer!:WebGLFramebuffer
  private baseDirty=true
  private locations=new Map<string,WebGLUniformLocation|null>()
  private attribute=0
  private source=document.createElement('canvas')
  private content=document.createElement('canvas')
  private frame=0
  private configureFrame=0
  private disposed=false
  private lost=false
  private revision=0
  private key=''
  private backdropKey=''
  private painter:Painter|null=null
  private settings:AppearanceSettings|null=null
  private dark=false
  private reduced=false
  private suspended=false
  private width=0
  private dpr=1
  private motion=new TabFluidMotion()
  private pressure=0
  private pressureTarget=0
  private pressureVelocity=0
  private lastTime=0
  private onLost=(event:Event)=>{event.preventDefault();this.lost=true;this.stop();delete this.host.dataset.liquidTabsReady}
  private onRestored=()=>{
    if(this.disposed)return
    try {this.initialize();this.lost=false;this.motion.snap();this.pressure=this.pressureTarget;this.pressureVelocity=0;this.upload();this.baseDirty=true;this.draw();this.host.dataset.liquidTabsReady='webgl'}
    catch {delete this.host.dataset.liquidTabsReady}
  }
  private constructor(private host:HTMLElement,private canvas:HTMLCanvasElement,private gl:WebGLRenderingContext){
    this.initialize()
    canvas.className='mobile-tabbar__glass';canvas.setAttribute('aria-hidden','true');canvas.dataset.material='bottom-tabs-two-layer'
    // Inline placement also applies to the dynamically created canvas in scoped SFC styles.
    canvas.style.cssText=`position:absolute;left:-${PAD+1}px;top:-${PAD+1}px;z-index:0;pointer-events:none;max-width:none;`
    canvas.addEventListener('webglcontextlost',this.onLost)
    canvas.addEventListener('webglcontextrestored',this.onRestored)
    host.append(canvas)
  }
  private initialize():void{
    const gl=this.gl
    const compile=(type:number,code:string)=>{const s=gl.createShader(type);if(!s)throw Error('shader allocation');gl.shaderSource(s,code);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS)){const message=gl.getShaderInfoLog(s);gl.deleteShader(s);throw Error(message||'shader compile')}return s}
    const makeProgram=(fragmentSource:string)=>{
      const vertex=compile(gl.VERTEX_SHADER,VERTEX),fragment=compile(gl.FRAGMENT_SHADER,fragmentSource),program=gl.createProgram()
      if(!program)throw Error('program allocation')
      gl.attachShader(program,vertex);gl.attachShader(program,fragment);gl.linkProgram(program);gl.deleteShader(vertex);gl.deleteShader(fragment)
      if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw Error(gl.getProgramInfoLog(program)||'program link')
      return program
    }
    this.program=makeProgram(FRAGMENT);this.baseProgram=makeProgram('#define CACHE_PASS\n'+FRAGMENT)
    this.locations.clear();this.attribute=gl.getAttribLocation(this.program,'position')
    const buffer=gl.createBuffer();if(!buffer)throw Error('buffer allocation');this.buffer=buffer
    gl.bindBuffer(gl.ARRAY_BUFFER,buffer);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW)
    this.textures=[]
    for(let i=0;i<2;i++){const texture=gl.createTexture();if(!texture)throw Error('texture allocation');this.textures.push(texture);gl.activeTexture(gl.TEXTURE0+i);gl.bindTexture(gl.TEXTURE_2D,texture);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE)}
    const texture=gl.createTexture(),framebuffer=gl.createFramebuffer()
    if(!texture||!framebuffer)throw Error('base cache allocation')
    this.baseTexture=texture;this.framebuffer=framebuffer;this.baseDirty=true
    gl.activeTexture(gl.TEXTURE2);gl.bindTexture(gl.TEXTURE_2D,texture)
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR)
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE)
  }
  private location(name:string):WebGLUniformLocation|null{
    if(!this.locations.has(name))this.locations.set(name,this.gl.getUniformLocation(this.program,name))
    return this.locations.get(name)??null
  }
  private scheduleConfigure=()=>{
    if(this.disposed||this.configureFrame||!this.settings)return
    this.configureFrame=requestAnimationFrame(()=>{this.configureFrame=0;if(this.settings)void this.configure(this.settings,this.dark,true)})
  }
  async configure(settings:AppearanceSettings,dark:boolean,force=false):Promise<void>{
    if(this.disposed)return
    this.settings=settings;this.dark=dark
    const root=this.host.closest<HTMLElement>('.mobile-tabbar'),rect=root?.getBoundingClientRect()
    if(!rect||rect.width<1||rect.height<1){this.stop();this.key='';this.motion.snap();this.pressure=this.pressureTarget;this.pressureVelocity=0;return}
    const width=rect.width,dpr=Math.min(1.5,window.devicePixelRatio||1),items=[...this.host.querySelectorAll<HTMLElement>('.mobile-tabbar__item')]
    const labels=items.map(item=>item.querySelector('span')?.textContent?.trim()||'')
    const font=getComputedStyle(items[0]??this.host).fontFamily
    const key=JSON.stringify([width,rect.left,rect.top,innerWidth,innerHeight,dpr,dark,settings.wallpaper,settings.wallpaperSrc,settings.wallpaperBlur,settings.wallpaperDim,settings.glassOpacity,settings.glassRefraction,settings.glassThickness,settings.glassDispersion,settings.glassSaturation,labels,font])
    if(key===this.key&&!force)return
    const revision=++this.revision
    const backdropKey=JSON.stringify([settings.wallpaper,settings.wallpaperSrc,dark])
    if(backdropKey!==this.backdropKey){this.backdropKey=backdropKey;this.painter=createBackdrop(settings,this.scheduleConfigure)}
    const images=await Promise.all(items.map(async item=>{const svg=item.querySelector('svg');return svg?imageFromSvg(svg):null})).catch(()=>null)
    if(this.disposed||revision!==this.revision||!images)return
    this.width=width;this.dpr=dpr
    const w=Math.ceil((width+PAD*2)*dpr),h=Math.ceil((64+PAD*2)*dpr)
    for(const c of [this.source,this.content,this.canvas]){if(c.width!==w)c.width=w;if(c.height!==h)c.height=h}
    this.canvas.style.width=width+PAD*2+'px';this.canvas.style.height=64+PAD*2+'px'
    const source=this.source.getContext('2d'),content=this.content.getContext('2d');if(!source||!content)return
    source.setTransform(dpr,0,0,dpr,0,0);source.clearRect(0,0,width+PAD*2,64+PAD*2)
    source.fillStyle=getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()||(dark?'#0d141d':'#f4f7fa');source.fillRect(0,0,width+PAD*2,64+PAD*2)
    source.save();source.translate(PAD-rect.left,PAD-rect.top);source.translate(-innerWidth*.06,-innerHeight*.08)
    source.filter=`blur(${Math.hypot(8,settings.wallpaperBlur)}px)`
    this.painter?.(source,innerWidth*1.12,innerHeight*1.16);source.restore()
    if(settings.wallpaperDim){source.fillStyle=`rgba(0,0,0,${settings.wallpaperDim/145})`;source.fillRect(0,0,width+PAD*2,64+PAD*2)}
    content.setTransform(dpr,0,0,dpr,0,0);content.clearRect(0,0,width+PAD*2,64+PAD*2);content.fillStyle='#fff';content.font=`500 11px ${font}`;content.textAlign='center';content.textBaseline='alphabetic'
    const cell=(width-8)/4
    for(let i=0;i<items.length;i++){
      const x=PAD+4+cell*(i+.5),image=images[i];if(image)content.drawImage(image,x-12,PAD+11,24,24)
      let text=labels[i];while(text.length>1&&content.measureText(text).width>cell-6)text=text.slice(0,-2)+'…'
      content.save();content.beginPath();content.rect(PAD+4+cell*i,PAD+35,cell,20);content.clip();content.fillText(text,x,PAD+49);content.restore()
    }
    this.key=key
    if(this.lost)return
    this.upload();this.baseDirty=true;this.draw();this.host.dataset.liquidTabsReady='webgl'
  }
  private upload():void{
    const gl=this.gl;gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,0);gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL,0)
    for(const [i,c] of [this.source,this.content].entries()){gl.activeTexture(gl.TEXTURE0+i);gl.bindTexture(gl.TEXTURE_2D,this.textures[i]);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,c)}
  }
  setPosition(value:number,immediate=false):void{
    if(this.reduced||this.suspended)this.motion.snap(value)
    else if(immediate&&this.motion.dragging)this.motion.follow(value,performance.now())
    else if(immediate)this.motion.snap(value)
    else this.motion.setTarget(value)
    if(this.reduced)this.draw();else this.animate()
  }
  setDragging(value:boolean):void{
    this.motion.setDragging(value,performance.now())
    if(this.reduced)this.motion.snap();else this.animate()
  }
  setPressed(value:boolean):void{this.pressureTarget=value?1:0;if(this.reduced||this.suspended){this.pressure=this.pressureTarget;this.pressureVelocity=0;this.draw()}else this.animate()}
  setReduced(value:boolean):void{this.reduced=value;if(value){this.stop();this.motion.snap();this.pressure=this.pressureTarget;this.pressureVelocity=0;this.draw()}}
  setSuspended(value:boolean):void{
    if(this.suspended===value)return
    this.suspended=value
    if(value){this.stop();this.motion.snap();this.pressure=this.pressureTarget;this.pressureVelocity=0}
    else this.draw()
  }
  private animate():void{if(this.disposed||this.lost||this.suspended||this.frame)return;this.lastTime=performance.now();this.frame=requestAnimationFrame(this.tick)}
  private tick=(time:number)=>{
    this.frame=0;if(this.disposed||this.lost)return
    const dt=Math.min(.032,Math.max(.001,(time-this.lastTime)/1000));this.lastTime=time
    const fluidMoving=this.motion.step(dt)
    this.pressureVelocity+=((this.pressureTarget-this.pressure)*520-this.pressureVelocity*38)*dt;this.pressure+=this.pressureVelocity*dt
    const moving=fluidMoving||Math.abs(this.pressureTarget-this.pressure)>.0005||Math.abs(this.pressureVelocity)>.004
    if(!moving){this.motion.snap();this.pressure=this.pressureTarget;this.pressureVelocity=0}
    this.draw();if(moving)this.frame=requestAnimationFrame(this.tick)
  }
  private draw():void{
    if(this.disposed||this.lost||this.suspended||!this.width||!this.settings)return
    const gl=this.gl,p=this.settings;gl.viewport(0,0,this.canvas.width,this.canvas.height);gl.disable(gl.BLEND);gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);gl.useProgram(this.program);gl.bindBuffer(gl.ARRAY_BUFFER,this.buffer);gl.enableVertexAttribArray(this.attribute);gl.vertexAttribPointer(this.attribute,2,gl.FLOAT,false,0,0)
    for(let i=0;i<2;i++){gl.activeTexture(gl.TEXTURE0+i);gl.bindTexture(gl.TEXTURE_2D,this.textures[i])}
    if(this.baseDirty){
      gl.uniform1i(this.location('wallpaper'),0);gl.uniform1i(this.location('glyphs'),1);gl.uniform1i(this.location('baseScene'),2)
      gl.uniform2f(this.location('extent'),this.width+PAD*2,64+PAD*2)
      const values={barWidth:this.width,dark:Number(this.dark),strength:p.glassRefraction/56,thickness:p.glassThickness/26,dispersion:p.glassDispersion/35,tint:Math.max(.04,Math.min(.65,.4*p.glassOpacity/82)),saturation:1.5*p.glassSaturation/130,pixelRatio:this.dpr}
      for(const [name,value] of Object.entries(values))gl.uniform1f(this.location(name),value)
      // Do not sample the attached texture during the bake pass.
      gl.activeTexture(gl.TEXTURE2);gl.bindTexture(gl.TEXTURE_2D,this.textures[0])
      gl.activeTexture(gl.TEXTURE3);gl.bindTexture(gl.TEXTURE_2D,this.baseTexture)
      gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,this.canvas.width,this.canvas.height,0,gl.RGBA,gl.UNSIGNED_BYTE,null)
      gl.bindFramebuffer(gl.FRAMEBUFFER,this.framebuffer)
      gl.framebufferTexture2D(gl.FRAMEBUFFER,gl.COLOR_ATTACHMENT0,gl.TEXTURE_2D,this.baseTexture,0)
      if(gl.checkFramebufferStatus(gl.FRAMEBUFFER)!==gl.FRAMEBUFFER_COMPLETE){gl.bindFramebuffer(gl.FRAMEBUFFER,null);throw Error('base cache framebuffer incomplete')}
      gl.useProgram(this.baseProgram)
      const baseAttribute=gl.getAttribLocation(this.baseProgram,'position');gl.enableVertexAttribArray(baseAttribute);gl.vertexAttribPointer(baseAttribute,2,gl.FLOAT,false,0,0)
      gl.uniform1i(gl.getUniformLocation(this.baseProgram,'wallpaper'),0);gl.uniform2f(gl.getUniformLocation(this.baseProgram,'extent'),this.width+PAD*2,64+PAD*2)
      for(const [name,value] of Object.entries(values))gl.uniform1f(gl.getUniformLocation(this.baseProgram,name),value)
      gl.drawArrays(gl.TRIANGLE_STRIP,0,4)
      gl.bindFramebuffer(gl.FRAMEBUFFER,null);gl.useProgram(this.program)
      gl.enableVertexAttribArray(this.attribute);gl.vertexAttribPointer(this.attribute,2,gl.FLOAT,false,0,0)
      this.baseDirty=false
    }
    gl.activeTexture(gl.TEXTURE2);gl.bindTexture(gl.TEXTURE_2D,this.baseTexture)
    const deformation=this.reduced?[0,0,0,0]:this.motion.sample(this.pressureVelocity);gl.uniform4f(this.location('flow'),deformation[0],deformation[1],deformation[2],deformation[3])
    gl.uniform1f(this.location('selected'),this.motion.position);gl.uniform1f(this.location('press'),Math.max(0,Math.min(1,this.pressure)))
    gl.drawArrays(gl.TRIANGLE_STRIP,0,4)
  }
  private stop():void{if(this.frame)cancelAnimationFrame(this.frame);this.frame=0}
  dispose():void{
    if(this.disposed)return;this.disposed=true;this.stop();if(this.configureFrame)cancelAnimationFrame(this.configureFrame)
    this.canvas.removeEventListener('webglcontextlost',this.onLost);this.canvas.removeEventListener('webglcontextrestored',this.onRestored)
    for(const texture of this.textures)this.gl.deleteTexture(texture)
    this.gl.deleteTexture(this.baseTexture);this.gl.deleteFramebuffer(this.framebuffer)
    this.gl.deleteBuffer(this.buffer);this.gl.deleteProgram(this.program);this.gl.deleteProgram(this.baseProgram);this.gl.getExtension('WEBGL_lose_context')?.loseContext();this.canvas.remove();delete this.host.dataset.liquidTabsReady
  }
}
