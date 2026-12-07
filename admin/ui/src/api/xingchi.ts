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

export * from './xingchi-rewards'
export * from './xingchi-inflight'
export * from './xingchi-concurrency'
