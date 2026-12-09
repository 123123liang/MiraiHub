/** UI-M01: PR152 官网接口；凭据仅由后端按 account_id 读取。 */
import { http } from './http'

export interface XingchiOpenSiteResult {
  ok?: boolean
  url?: string
  error?: string
  code?: string
  private?: boolean
  prefilled?: boolean
}

/** 独立无痕打开；只预填，不提交登录，不抓 token，不启动 job。 */
export function openXingchiSite(accountId: number): Promise<XingchiOpenSiteResult> {
  return http<XingchiOpenSiteResult>('POST', '/api/xingchi/open-site', { body: { account_id: accountId } })
}

export interface XingchiResumeResult {
  ok?: boolean
  id?: number
  email?: string
  health?: string
  health_reason?: string
  error?: string
}

/** 取消「今日不接单」；后端清停车 + 清余额门，并异步复核余额。 */
export function resumeXingchiAccount(accountId: number): Promise<XingchiResumeResult> {
  return http<XingchiResumeResult>('POST', '/api/xingchi/accounts/' + Number(accountId) + '/resume')
}

export type XingchiQuotaPickMode = 'on' | 'shadow' | 'off'

export interface XingchiQuotaPickModeResult {
  ok?: boolean
  mode: XingchiQuotaPickMode
  default?: string
  file?: string
  error?: string
}

/** 星驰额度计划选号模式：即时生效，不需要重启。 */
export function getQuotaPickMode(): Promise<XingchiQuotaPickModeResult> {
  return http<XingchiQuotaPickModeResult>('GET', '/api/xingchi/quota-pick-mode')
}
export function setQuotaPickMode(mode: XingchiQuotaPickMode): Promise<XingchiQuotaPickModeResult> {
  return http<XingchiQuotaPickModeResult>('PUT', '/api/xingchi/quota-pick-mode', { body: { mode } })
}

export * from './xingchi-rewards'
export * from './xingchi-inflight'
export * from './xingchi-concurrency'
