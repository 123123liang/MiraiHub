/** Adapt only the reward producer into the existing account-job display contract. */
import { toJobItem, type AccountJobItem, type AccountJobSnapshot } from './accounts'
import { rewardAmount, rewardCount, rewardReasonText } from './xingchi-rewards'
import { fmtCredit, fmtInt } from '@/utils/format'
import { t as defaultTranslate, type MessageKey, type Translate } from '@/i18n'

export function isXingchiRewardJob(snapshot: { key?: unknown } | null | undefined): boolean {
  return snapshot?.key === 'xingchi-checkin' || snapshot?.key === 'xingchi-redeem'
}

const CHECKIN_KEYS: Record<string, MessageKey> = {
  ok: 'page.accounts.rewardStatusOk', already: 'page.accounts.rewardStatusAlready',
  busy: 'page.accounts.rewardStatusBusy', failed: 'page.accounts.rewardStatusFailed',
  skipped: 'page.accounts.rewardStatusSkipped',
  disabled: 'page.accounts.rewardStatusSkipped', outside_window: 'page.accounts.rewardStatusSkipped',
  need_login: 'page.accounts.rewardJobNeedLogin',
}

export function toXingchiRewardJobSnapshot(snapshot: AccountJobSnapshot, translate?: Translate): AccountJobSnapshot {
  const tr = translate ?? defaultTranslate
  const rows = Array.isArray(snapshot.items) ? snapshot.items : []
  const result = snapshot.result && typeof snapshot.result === 'object' ? snapshot.result : {}
  const completed = rewardCount(snapshot.done) ?? rewardCount(snapshot.items_total) ?? rows.length
  const successCount = rewardCount(result.ok)
  const succeeded = successCount ?? rows.filter((row) => row?.state === 'ok').length
  // run_all.ok is a success count; unstarted/in-progress accounts are not failures.
  const failed = successCount !== null
    ? Math.max(0, completed - succeeded) : rows.filter((row) => row?.state === 'error').length
  const total = rewardCount(snapshot.total) ?? rewardCount(result.total) ?? completed
  const pending = Math.max(0, total - Math.max(completed, succeeded))
  const backendFailed = snapshot.status === 'failed' || result.ok === false
  const terminal = snapshot.status !== 'running'
  const summaryBase = backendFailed ? tr('page.accounts.rewardJobFailed')
    : terminal && successCount !== null ? tr('page.accounts.rewardJobSummary', { succeeded, failed, pending })
      : tr('page.accounts.rewardJobProgressSummary', { completed, total, succeeded, failed })
  const reason = rewardReasonText(result.reason_code, tr)
  const summary = reason ? summaryBase + ' · ' + reason : summaryBase
  const key = isXingchiRewardJob(snapshot) ? snapshot.key : undefined
  const title = tr(key === 'xingchi-checkin' ? 'page.accounts.toolbarCheckinAll'
    : key === 'xingchi-redeem' ? 'page.accounts.toolbarRedeemAll' : 'page.accounts.rewardJobTitle')
  return {
    job_id: snapshot.job_id, key, title,
    status: terminal && (backendFailed || failed > 0) ? 'failed' : snapshot.status,
    total, done: completed,
    percent: typeof snapshot.percent === 'number' && Number.isFinite(snapshot.percent)
      ? Math.min(100, Math.max(0, snapshot.percent)) : total > 0 ? Math.round(completed / total * 100) : 0,
    items_total: rewardCount(snapshot.items_total) ?? completed,
    items_truncated: snapshot.items_truncated === true,
    items: rows.map((row) => {
      const checkin = typeof row?.checkin === 'string' ? row.checkin : ''
      const checkinKey = Object.prototype.hasOwnProperty.call(CHECKIN_KEYS, checkin) ? CHECKIN_KEYS[checkin] : undefined
      const amount = rewardAmount(row?.amount)
      const balance = rewardAmount(row?.balance)
      const drawn = rewardCount(row?.drawn)
      const boxes = rewardCount(row?.boxes)
      const state = row?.state === 'ok' ? tr('page.accounts.rewardStatusOk')
        : row?.state === 'error' ? tr('page.accounts.rewardStatusFailed') : tr('page.accounts.rewardUnknown')
      const reason = rewardReasonText(row?.reason_code, tr)
      const summary = tr('page.accounts.rewardJobItemSummary', { state, checkin: tr(checkinKey || 'page.accounts.rewardUnknown'),
        amount: amount === null ? '—' : fmtCredit(amount), balance: balance === null ? '—' : fmtCredit(balance),
        drawn: drawn === null ? '—' : fmtInt(drawn), boxes: boxes === null ? '—' : fmtInt(boxes) })
      return {
        account_id: rewardCount(row?.id) || undefined, ok: row?.state === 'ok',
        summary: reason ? summary + ' · ' + reason : summary,
      }
    }),
    result: { succeeded, failed, summary, ...(result.ok === false ? { ok: false } : {}) },
    error: backendFailed ? summary : null,
  }
}

export function toXingchiRewardJobItem(snapshot: AccountJobSnapshot, translate?: Translate): AccountJobItem {
  const safe = toXingchiRewardJobSnapshot(snapshot, translate)
  const incompleteItems = snapshot.items_truncated === true && rewardCount(snapshot.result?.ok) === null
  // Preserve a confirmed zero; the generic legacy adapter uses truthy fallbacks.
  return { ...toJobItem(safe, translate)!, succeeded: incompleteItems ? undefined : rewardCount(safe.result?.succeeded) ?? undefined,
    failed: incompleteItems ? undefined : rewardCount(safe.result?.failed) ?? undefined }
}
