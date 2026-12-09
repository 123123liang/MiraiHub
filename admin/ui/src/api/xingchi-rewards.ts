/** Existing authenticated reward APIs and safe display projections. */
import { http } from './http'
import type { AccountJobSnapshot } from './accounts'
import { fmtCredit, fmtFullTime, fmtInt, fmtRelative } from '@/utils/format'
import { t as defaultTranslate, type MessageKey, type Translate } from '@/i18n'

export interface XingchiJobStart { ok?: boolean; job_id?: string; total?: number; reused?: boolean }
export interface XingchiRedeemOptions { draw?: boolean; box?: boolean }
export interface XingchiRewardStatusItem {
  account_id: number
  claimed_today?: boolean | null
  checkin_amount?: number | null
  tickets_available?: number | null
  tickets_used?: number | null
  boxes_available?: number | null
  boxes_opened?: number | null
  balance?: number | null
  day?: string | null
  checkin_status?: string | null
  last_run_at?: string | null
  has_error?: boolean | null
  last_reason_code?: string | null
  /** Older servers may send text; only its presence is used, never its contents. */
  last_error?: string | null
}
export interface XingchiRewardStatusPayload { items?: XingchiRewardStatusItem[] }
export interface XingchiRewardEvent {
  id: number
  account_id: number
  day?: string | null
  action?: string | null
  status?: string | null
  amount?: number | null
  reason_code?: string | null
  created_at?: string | null
}
export interface XingchiRewardEventsPayload { items?: XingchiRewardEvent[] }
export interface XingchiRedeemOneResult {
  ok?: boolean
  drawn?: number | null
  boxes?: number | null
  skipped?: string
  reason_code?: string | null
}

export function startCheckinAll(): Promise<XingchiJobStart> {
  return http<XingchiJobStart>('POST', '/api/xingchi/checkin-all')
}
export function startRedeemAll(options: XingchiRedeemOptions = {}): Promise<XingchiJobStart> {
  const body: XingchiRedeemOptions = {}
  if (options.draw !== undefined) body.draw = options.draw
  if (options.box !== undefined) body.box = options.box
  return http<XingchiJobStart>('POST', '/api/xingchi/redeem-all', { body })
}
export function redeemAccount(accountId: number): Promise<XingchiRedeemOneResult> {
  return http<XingchiRedeemOneResult>('POST', '/api/xingchi/redeem/' + Number(accountId))
}
export function getRewardStatus(options: { accountId?: number } = {}, signal?: AbortSignal): Promise<XingchiRewardStatusPayload> {
  return http<XingchiRewardStatusPayload>('GET', '/api/xingchi/reward-status', {
    query: options.accountId === undefined ? undefined : { account_id: options.accountId }, signal,
  })
}
export function getRewardEvents(accountId: number, limit = 50, signal?: AbortSignal): Promise<XingchiRewardEventsPayload> {
  return http<XingchiRewardEventsPayload>('GET', '/api/xingchi/reward-events', {
    query: { account_id: Number(accountId), limit: Math.min(500, Math.max(1, Math.trunc(Number(limit) || 50))) }, signal,
  })
}

/** Missing/null/nonfinite values remain unknown; confirmed zero remains zero. */
export function rewardCount(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null
}
/** Amounts have a separate display contract from discrete ticket/box counts. */
export function rewardAmount(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
}
export function normalizeRewardItems<T>(payload: unknown): T[] {
  if (Array.isArray(payload)) return payload as T[]
  const items = (payload as { items?: unknown } | null | undefined)?.items
  return Array.isArray(items) ? items as T[] : []
}
const REWARD_REASON_KEYS: Record<string, MessageKey> = {
  need_login: 'page.accounts.rewardReasonNeedLogin',
  credential_persist_failed: 'page.accounts.rewardReasonPersistFailed',
  busy: 'page.accounts.rewardReasonBusy',
  no_ticket: 'page.accounts.rewardReasonNoTicket',
  no_chance: 'page.accounts.rewardReasonNoChance',
  daily_limit: 'page.accounts.rewardReasonDailyLimit',
  budget_exceeded: 'page.accounts.rewardReasonBudget',
  disabled: 'page.accounts.rewardReasonDisabled',
  outside_window: 'page.accounts.rewardReasonOutsideWindow',
  network_error: 'page.accounts.rewardReasonNetwork',
  upstream_failed: 'page.accounts.rewardReasonUpstream',
  account_unavailable: 'page.accounts.rewardReasonAccount',
}
/** Display only local labels for known machine codes, including legacy responses. */
export function rewardReasonText(code: unknown, translate?: Translate): string {
  const key = typeof code === 'string' && Object.prototype.hasOwnProperty.call(REWARD_REASON_KEYS, code)
    ? REWARD_REASON_KEYS[code] : undefined
  return key ? (translate ?? defaultTranslate)(key) : ''
}
export type RewardCheckinState = 'ok' | 'none' | 'failed' | 'unknown'
export interface RewardCellView {
  accountId: number
  state: RewardCheckinState
  checkinText: string
  checkinAmount: number | null
  tickets: number | null
  boxes: number | null
  ticketsText: string
  boxesText: string
  title: string
  stale: boolean
}
export function toRewardCell(item: XingchiRewardStatusItem | null | undefined, translate?: Translate, stale = false): RewardCellView {
  const tr = translate ?? defaultTranslate
  const amount = rewardAmount(item?.checkin_amount)
  const tickets = rewardCount(item?.tickets_available)
  const boxes = rewardCount(item?.boxes_available)
  const hasError = item?.has_error === true || (item?.has_error === undefined
    && typeof item?.last_error === 'string' && Boolean(item.last_error.trim()))
  const reasonText = rewardReasonText(item?.last_reason_code, tr)
  const state: RewardCheckinState = item?.claimed_today === true ? 'ok'
    : item?.claimed_today === false ? hasError ? 'failed' : 'none' : 'unknown'
  const checkinText = state === 'ok'
    ? amount !== null && amount > 0 ? tr('page.accounts.rewardCheckinOk', { amount: fmtCredit(amount) }) : tr('page.accounts.rewardCheckinDone')
    : tr(state === 'none' ? 'page.accounts.rewardCheckinNone' : state === 'failed' ? 'page.accounts.rewardStatusFailed' : 'page.accounts.rewardUnknown')
  const ticketsText = tr('page.accounts.rewardTickets', { count: tickets === null ? '—' : fmtInt(tickets) })
  const boxesText = tr('page.accounts.rewardBoxes', { count: boxes === null ? '—' : fmtInt(boxes) })
  const title = [checkinText, ticketsText, boxesText]
  if (item?.last_run_at) title.push(tr('page.accounts.rewardLastRun', { time: fmtFullTime(item.last_run_at) }))
  if (reasonText) title.push(tr('page.accounts.rewardLastReason', { reason: reasonText }))
  else if (hasError) title.push(tr('page.accounts.rewardLastErrorSafe'))
  if (stale) title.push(tr('page.accounts.rewardStale'))
  return { accountId: rewardCount(item?.account_id) || 0, state, checkinText, checkinAmount: amount,
    tickets, boxes, ticketsText, boxesText, title: title.join(' · '), stale }
}
export function toRewardCells(items: ReadonlyArray<XingchiRewardStatusItem>, translate?: Translate, stale = false): Map<number, RewardCellView> {
  const cells = new Map<number, RewardCellView>()
  for (const item of items) {
    const id = rewardCount(item?.account_id)
    if (id) cells.set(id, toRewardCell(item, translate, stale))
  }
  return cells
}
export interface RewardEventView {
  key: string
  actionLabel: string
  statusLabel: string
  statusTone: 'ok' | 'warn' | 'danger' | 'neutral'
  amountText: string
  day: string
  timeText: string
  timeTitle: string
}
const ACTION_KEYS: Record<string, MessageKey> = {
  checkin: 'page.accounts.rewardActionCheckin', draw: 'page.accounts.rewardActionDraw', box: 'page.accounts.rewardActionBox',
}
const STATUS_KEYS: Record<string, MessageKey> = {
  ok: 'page.accounts.rewardStatusOk', already: 'page.accounts.rewardStatusAlready', busy: 'page.accounts.rewardStatusBusy',
  no_ticket: 'page.accounts.rewardStatusNoTicket', failed: 'page.accounts.rewardStatusFailed', skipped: 'page.accounts.rewardStatusSkipped',
}
const STATUS_TONES: Record<string, RewardEventView['statusTone']> = {
  ok: 'ok', already: 'neutral', busy: 'warn', no_ticket: 'warn', failed: 'danger', skipped: 'neutral',
}
export function toRewardEventViews(items: ReadonlyArray<XingchiRewardEvent>, translate?: Translate): RewardEventView[] {
  const tr = translate ?? defaultTranslate
  return items.map((item, index) => {
    const action = typeof item?.action === 'string' ? item.action : ''
    const status = typeof item?.status === 'string' ? item.status : ''
    const amount = rewardAmount(item?.amount)
    const time = typeof item?.created_at === 'string' && Number.isFinite(Date.parse(item.created_at)) ? item.created_at : ''
    const actionKey = Object.prototype.hasOwnProperty.call(ACTION_KEYS, action) ? ACTION_KEYS[action] : undefined
    const statusKey = Object.prototype.hasOwnProperty.call(STATUS_KEYS, status) ? STATUS_KEYS[status] : undefined
    const statusTone = Object.prototype.hasOwnProperty.call(STATUS_TONES, status) ? STATUS_TONES[status] : 'neutral'
    return { key: String(rewardCount(item?.id) ?? index) + ':' + index,
      actionLabel: tr(actionKey || 'page.accounts.rewardUnknown'),
      statusLabel: tr(statusKey || 'page.accounts.rewardUnknown'),
      statusTone,
      amountText: amount === null ? '—' : (amount > 0 ? '+' : '') + fmtCredit(amount),
      day: typeof item?.day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(item.day) ? item.day : '',
      timeText: time ? fmtRelative(time) : '—', timeTitle: time ? fmtFullTime(time) : '',
    }
  })
}
export function jobSnapshotFrom(start: XingchiJobStart | null | undefined, title: string): AccountJobSnapshot | null {
  if (start?.ok === false || typeof start?.job_id !== 'string' || !start.job_id.trim()) return null
  return { job_id: start.job_id, title, status: 'running', total: rewardCount(start.total) ?? 0, done: 0, percent: 0 }
}
