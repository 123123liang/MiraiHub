import { describe, expect, it } from 'vitest'
import { metersById, parseMetersSnapshot } from '@/api/xingchi-meters'
import { sortAccountRows, toAccountRows, type AccountItem, type AccountRow } from '@/api/accounts'

const row = (id: number, inflight: number, balance: number, today: number): AccountRow => toAccountRows([{
  id, platform: 'xingchi', name: 'a' + id, uid: '', status: 'active', balance_total: balance,
  balance_remain: balance, model_limits: [], inflight, inflight_limit: 10,
}] as unknown as AccountItem[])[0]

describe('xingchi meters parser', () => {
  it('parses the complete snapshot and drops invalid rows', () => {
    const snapshot = parseMetersSnapshot({
      revision: 'r1', generated_at: '2026-12-08T18:00:00+08:00', accounts: [
        { account_id: 1, balance: 100, tickets: 0, tickets_total: 2, tickets_used: 2,
          ticket_gap: 90, next_tier_spend: 600, tier_gap: 500, inflight: 3, inflight_limit: 10 },
        { account_id: 0, balance: 1 },
        { account_id: 2, balance: null, tickets: null },
      ],
    })
    expect(snapshot?.revision).toBe('r1')
    expect(snapshot?.accounts.map((item) => item.account_id)).toEqual([1, 2])
    expect(snapshot?.accounts[0].tickets_total).toBe(2)
    expect(snapshot?.accounts[1].balance).toBeNull()
    expect(metersById(snapshot).get(1)?.ticket_gap).toBe(90)
  })

  it('rejects an invalid envelope and never throws', () => {
    expect(parseMetersSnapshot(null)).toBeNull()
    expect(parseMetersSnapshot({ accounts: [] })).toBeNull()
    expect(parseMetersSnapshot({ revision: 'r', accounts: 'x' })).toBeNull()
    expect(parseMetersSnapshot({ revision: 'r', accounts: [null, 1, 'x'] })?.accounts).toEqual([])
  })
})

describe('account filters', () => {
  it('matches #id as a search token', async () => {
    const { filterAccountRows } = await import('@/api/accounts')
    const rows = [row(1, 0, 100, 0), row(2, 0, 50, 0)]
    expect(filterAccountRows(rows, { q: '#2' }).map((item) => item.id)).toEqual([2])
    expect(filterAccountRows(rows, { q: 'a1' }).map((item) => item.id)).toEqual([1])
  })
})

describe('account sort snapshot', () => {
  it('uses the 5s capture for dynamic keys and falls back for fixed keys', () => {
    const rows = [row(1, 2, 100, 10), row(2, 7, 50, 20)]
    const captured = new Map([[1, 9], [2, 1]])
    const desc = sortAccountRows(rows, 'inflight', 'desc', undefined, captured)
    expect(desc.map((item) => item.id)).toEqual([1, 2])
    const byName = sortAccountRows(rows, 'name', 'asc', undefined, captured)
    expect(byName.map((item) => item.name)).toEqual(['a1', 'a2'])
    const byCredits = sortAccountRows(rows, 'credits', 'desc', undefined, captured)
    // captured map only has values for inflight in practice; credits falls back to live rows.
    expect(byCredits.map((item) => item.id)).toEqual([1, 2])
  })
})
