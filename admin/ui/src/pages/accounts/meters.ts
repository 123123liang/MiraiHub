/** Merge the live SSE meters snapshot into table rows (display fields only). */
import {
  accountStatusMeta,
  type AccountQuotaView,
  type AccountRow,
} from '@/api/accounts'
import { metersById, type XingchiMeterAccount, type XingchiMetersSnapshot } from '@/api/xingchi-meters'
import { fmtInt, fmtRelative } from '@/utils/format'
import type { Translate } from '@/i18n'

function quotaOf(account: XingchiMeterAccount): AccountQuotaView {
  return {
    tickets: account.tickets,
    ticketsTotal: account.tickets_total,
    ticketsUsed: account.tickets_used,
    ticketsKnown: account.tickets_known,
    boxes: account.boxes,
    ticketGap: account.ticket_gap,
    ticketPending: account.ticket_pending,
    consumedTowardNext: account.consumed_toward_next,
    consumePerTicket: account.consume_per_ticket,
    spent: Number(account.today_credits) || 0,
    nextTierSpend: account.next_tier_spend,
    nextTierRebate: account.next_tier_rebate,
    tierGap: account.tier_gap,
    tierKnown: account.tier_known,
    tierMaxed: account.tier_maxed,
    observedAt: account.observed_at,
    dataSource: account.data_source,
    estimated: account.estimated,
    welfareResetAt: account.welfare_reset_at,
    lotteryResetAt: account.lottery_reset_at,
  }
}

/**
 * The list payload stays the source of identity/static fields; meters only
 * replace dynamic values. Unknown meters entries leave the row untouched.
 */
export function applyMeters(
  rows: AccountRow[],
  snapshot: XingchiMetersSnapshot | null,
  translate?: Translate,
): AccountRow[] {
  if (!snapshot) return rows
  const byId = metersById(snapshot)
  if (!byId.size) return rows
  return rows.map((row) => {
    const account = byId.get(row.id)
    if (!account) return row
    const raw = { ...row.raw } as AccountRow['raw'] & Record<string, unknown>
    if (account.health) {
      raw.health = account.health
      raw.health_reason = account.health_reason
    }
    if (account.status) raw.status = account.status
    if (account.last_used_at) raw.last_used_at = account.last_used_at
    const status = account.health
      ? accountStatusMeta(raw, translate)
      : {
          key: row.statusKey,
          label: row.statusLabel,
          title: row.statusTitle,
          tone: row.statusTone,
        }
    const balance = account.balance === null ? row.balanceRemain : account.balance
    return {
      ...row,
      status: row.status,
      statusKey: status.key,
      statusLabel: status.label,
      statusTitle: status.title,
      statusTone: status.tone,
      balanceRemain: balance,
      balanceSyncedAt: account.balance_synced_at,
      balanceEstimated: account.balance_estimated,
      balanceUnknown: account.balance === null,
      balanceTitle: account.balance === null ? '—' : fmtInt(balance),
      todayCredits: account.today_credits === null ? row.todayCredits : account.today_credits,
      todayRequests: account.today_requests,
      todayFailed: account.today_failed,
      todaySource: account.today_source,
      inflight: account.inflight === null ? row.inflight : account.inflight,
      inflightLimit: account.inflight_limit === null ? row.inflightLimit : account.inflight_limit,
      lastUsedText: account.last_used_at ? fmtRelative(account.last_used_at) : row.lastUsedText,
      lastUsedTitle: account.last_used_at || row.lastUsedTitle,
      quota: quotaOf(account),
      raw,
    }
  })
}
