/** Parsed, display-only Xingchi live meter snapshot (SSE `meters` event). */

export interface XingchiMeterAccount {
  account_id: number
  balance: number | null
  balance_synced_at: string | null
  balance_estimated: boolean
  today_credits: number | null
  today_requests: number
  today_failed: number
  today_source: string
  next_tier_spend: number | null
  next_tier_rebate: number | null
  tier_gap: number | null
  tier_known: boolean
  tier_maxed: boolean
  tickets: number | null
  tickets_total: number
  tickets_used: number
  tickets_known: boolean
  boxes: number | null
  consume_per_ticket: number | null
  consumed_toward_next: number | null
  ticket_gap: number | null
  ticket_pending: boolean
  observed_at: string | null
  data_source: string
  estimated: boolean
  inflight: number | null
  inflight_limit: number | null
  status: string
  health: string
  health_reason: string
  last_used_at: string | null
  welfare_reset_at: string | null
  lottery_reset_at: string | null
}

export interface XingchiMetersSnapshot {
  revision: string
  generated_at: string | null
  accounts: XingchiMeterAccount[]
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function int(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null
}

function text(value: unknown): string | null {
  return typeof value === 'string' ? value : null
}

function flag(value: unknown): boolean {
  return value === true
}

function accountOf(value: unknown): XingchiMeterAccount | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const row = value as Record<string, unknown>
  const id = int(row.account_id)
  if (id === null || id <= 0) return null
  return {
    account_id: id,
    balance: num(row.balance),
    balance_synced_at: text(row.balance_synced_at),
    balance_estimated: flag(row.balance_estimated),
    today_credits: num(row.today_credits),
    today_requests: int(row.today_requests) ?? 0,
    today_failed: int(row.today_failed) ?? 0,
    today_source: text(row.today_source) ?? '',
    next_tier_spend: num(row.next_tier_spend),
    next_tier_rebate: num(row.next_tier_rebate),
    tier_gap: num(row.tier_gap),
    tier_known: flag(row.tier_known),
    tier_maxed: flag(row.tier_maxed),
    tickets: int(row.tickets),
    tickets_total: int(row.tickets_total) ?? 0,
    tickets_used: int(row.tickets_used) ?? 0,
    tickets_known: flag(row.tickets_known),
    boxes: int(row.boxes),
    consume_per_ticket: num(row.consume_per_ticket),
    consumed_toward_next: num(row.consumed_toward_next),
    ticket_gap: num(row.ticket_gap),
    ticket_pending: flag(row.ticket_pending),
    observed_at: text(row.observed_at),
    data_source: text(row.data_source) ?? '',
    estimated: flag(row.estimated),
    inflight: int(row.inflight),
    inflight_limit: int(row.inflight_limit),
    status: text(row.status) ?? '',
    health: text(row.health) ?? '',
    health_reason: text(row.health_reason) ?? '',
    last_used_at: text(row.last_used_at),
    welfare_reset_at: text(row.welfare_reset_at),
    lottery_reset_at: text(row.lottery_reset_at),
  }
}

/** Invalid rows are dropped; an invalid envelope returns null and is ignored. */
export function parseMetersSnapshot(value: unknown): XingchiMetersSnapshot | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const data = value as Record<string, unknown>
  if (typeof data.revision !== 'string' || !data.revision) return null
  if (!Array.isArray(data.accounts)) return null
  const accounts: XingchiMeterAccount[] = []
  for (const item of data.accounts) {
    const account = accountOf(item)
    if (account) accounts.push(account)
  }
  return {
    revision: data.revision,
    generated_at: text(data.generated_at),
    accounts,
  }
}

export function metersById(snapshot: XingchiMetersSnapshot | null): Map<number, XingchiMeterAccount> {
  const map = new Map<number, XingchiMeterAccount>()
  for (const account of snapshot?.accounts ?? []) map.set(account.account_id, account)
  return map
}
