import { describe, expect, it } from 'vitest'
import { TabFluidMotion } from './tabFluidMotion'
function gesture(steps:number,dt:number){
 const m=new TabFluidMotion();m.snap(0);m.setDragging(true,0);let peak=0
 for(let i=1;i<=steps;i++){m.follow(2*i/steps,i*dt*1000);m.step(dt);peak=Math.max(peak,m.sample()[3])}
 return {m,peak}
}
describe('Gesture-driven liquid mass',()=>{
 it('produces more deformation for a fast stroke than a slow stroke to the same endpoint',()=>{
  const slow=gesture(40,.04),fast=gesture(4,.012)
  expect(fast.peak).toBeGreaterThan(slow.peak+.12)
  expect(fast.m.sample()[0]).toBeGreaterThan(.04)
 })
 it('keeps a trailing mass and reverses it smoothly when the finger turns back',()=>{
  const {m}=gesture(12,.016);const positive=m.sample()[0];let before=m.skew,maxStep=0
  for(let i=1;i<=12;i++){m.follow(2-i*.15,200+i*20);m.step(.02);maxStep=Math.max(maxStep,Math.abs(m.skew-before));before=m.skew}
  expect(positive).toBeGreaterThan(0);expect(m.sample()[0]).toBeLessThan(0);expect(m.skew).toBeLessThan(0);expect(maxStep).toBeLessThan(.4)
 })
 it('rebounds after release and reaches an exact static state in a bounded number of frames',()=>{
  const {m}=gesture(8,.016);m.setDragging(false,160);m.setTarget(2);let frames=0,moving=true
  while(moving&&frames<150){moving=m.step(1/60);frames++}
  expect(moving).toBe(false);expect(frames).toBeLessThan(125);expect(m.sample()).toEqual([0,0,0,0]);expect(m.position).toBe(2)
 })
 it('can immediately settle a live deformation for reduced motion or hidden layout',()=>{
  const {m}=gesture(6,.016);expect(m.sample()[3]).toBeGreaterThan(.1);m.snap(1)
  expect(m.sample()).toEqual([0,0,0,0]);expect(m.position).toBe(1);expect(m.trail).toBe(1);expect(m.step(.016)).toBe(false)
 })
 it('keeps extreme timing and boundary inputs finite and inside the optical overshoot allowance',()=>{
  const m=new TabFluidMotion();m.snap(0);m.setTarget(50)
  for(let i=0;i<150;i++){m.step(.5);expect(m.position).toBeGreaterThanOrEqual(-.08);expect(m.position).toBeLessThanOrEqual(3.08);expect(m.sample().every(Number.isFinite)).toBe(true)}
  expect(m.position).toBe(3);m.snap(-10);expect(m.position).toBe(0)
 })
})
