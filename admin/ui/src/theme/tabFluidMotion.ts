/** Gesture-driven deformation; no clock or animation loop is owned by this model. */
const clamp=(value:number,min:number,max:number)=>Math.max(min,Math.min(max,value))
export class TabFluidMotion {
  position=0
  target=0
  velocity=0
  trail=0
  trailVelocity=0
  skew=0
  skewVelocity=0
  compression=0
  compressionVelocity=0
  dragging=false
  private fingerVelocity=0
  private inputTime=0
  private inputPosition=0
  snap(value=this.target):void{
    this.position=this.target=this.trail=clamp(value,0,3)
    this.velocity=this.trailVelocity=this.skew=this.skewVelocity=this.compression=this.compressionVelocity=this.fingerVelocity=0
    this.inputTime=0;this.inputPosition=this.position
  }
  setTarget(value:number):void{this.target=clamp(value,0,3)}
  setDragging(value:boolean,time:number):void{
    if(this.dragging===value)return
    this.dragging=value
    if(value){this.inputTime=time;this.inputPosition=this.position;this.fingerVelocity=this.velocity}
    else{this.velocity=clamp(this.fingerVelocity*.2,-4,4);this.fingerVelocity=0;this.inputTime=0}
  }
  follow(value:number,time:number):void{
    const next=clamp(value,0,3)
    const dt=clamp((time-this.inputTime)/1000||1/60,1/120,.08)
    const speed=clamp((next-this.inputPosition)/dt,-24,24)
    const blend=1-Math.exp(-dt*35)
    this.fingerVelocity+=(speed-this.fingerVelocity)*blend
    this.position=this.target=next;this.velocity=0
    this.inputTime=time;this.inputPosition=next
  }
  step(seconds:number):boolean{
    const dt=clamp(seconds,.001,.032)
    if(this.dragging)this.fingerVelocity*=Math.exp(-dt*12)
    else{
      this.velocity+=((this.target-this.position)*420-this.velocity*34)*dt
      this.position=clamp(this.position+this.velocity*dt,-.08,3.08)
    }
    // A softer trailing mass gives the lens a neck instead of rigid translation.
    this.trailVelocity+=((this.position-this.trail)*150-this.trailVelocity*22)*dt
    this.trail=clamp(this.trail+this.trailVelocity*dt,-.08,3.08)
    const lag=clamp(this.position-this.trail,-.5,.5)
    const speed=this.dragging?this.fingerVelocity:this.velocity
    const skewTarget=clamp(lag*1.25+speed*.055,-.8,.8)
    const compressionTarget=clamp(Math.abs(lag)*.9+Math.abs(speed)*.035,0,.75)
    this.skewVelocity+=((skewTarget-this.skew)*230-this.skewVelocity*17)*dt
    this.skew=clamp(this.skew+this.skewVelocity*dt,-1,1)
    this.compressionVelocity+=((compressionTarget-this.compression)*260-this.compressionVelocity*19)*dt
    this.compression=clamp(this.compression+this.compressionVelocity*dt,-.18,1)
    const moving=Math.abs(this.position-this.target)>.0005||Math.abs(this.velocity)>.004||Math.abs(this.position-this.trail)>.0005||Math.abs(this.trailVelocity)>.004||Math.abs(this.skew)>.0008||Math.abs(this.skewVelocity)>.006||Math.abs(this.compression)>.0008||Math.abs(this.compressionVelocity)>.006||Math.abs(this.fingerVelocity)>.005
    if(!moving)this.snap()
    return moving
  }
  sample(pressureVelocity=0):[number,number,number,number]{
    const lag=clamp(this.position-this.trail,-.48,.48)
    const compression=clamp(this.compression+pressureVelocity*.045,-.18,.9)
    const energy=clamp(Math.abs(lag)*1.9+Math.abs(this.skew)*.22+Math.abs(compression)*.22,0,1)
    return [lag,this.skew,compression,energy]
  }
}
