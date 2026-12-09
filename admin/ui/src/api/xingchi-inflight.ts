import { stream } from './http'
import { parseMetersSnapshot, type XingchiMetersSnapshot } from './xingchi-meters'

export interface InflightSnapshot { revision: number; counts: Record<string, number> }
export type InflightEvent =
  | { event: 'inflight'; snapshot: InflightSnapshot }
  | { event: 'meters'; snapshot: XingchiMetersSnapshot }
  | { event: 'unavailable' | 'draining' | 'reauth' }

export function inflightCount(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null
}

/** Each event is a complete sparse snapshot, never a delta. */
export function parseInflightSnapshot(value: unknown): InflightSnapshot | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const data = value as Partial<InflightSnapshot>
  if (inflightCount(data.revision) === null || !data.counts ||
      typeof data.counts !== 'object' || Array.isArray(data.counts)) return null
  const counts: Record<string, number> = Object.create(null) as Record<string, number>
  for (const [id, value] of Object.entries(data.counts)) {
    const count = inflightCount(value)
    if (!/^[1-9]\d*$/.test(id) || !Number.isSafeInteger(Number(id)) || count === null) return null
    counts[id] = count
  }
  return { revision: data.revision!, counts }
}

/** Uses the existing authenticated HTTP stream, including its 401 handling. */
export function observeXingchiInflight(receive: (event: InflightEvent) => void, signal: AbortSignal): Promise<void> {
  return stream<unknown>('/api/xingchi/inflight/stream', undefined, (payload, meta) => {
    if (meta.event === 'inflight') {
      const snapshot = parseInflightSnapshot(payload)
      if (snapshot) receive({ event: 'inflight', snapshot })
    } else if (meta.event === 'meters') {
      const snapshot = parseMetersSnapshot(payload)
      if (snapshot) receive({ event: 'meters', snapshot })
    } else if (meta.event === 'unavailable' || meta.event === 'draining' || meta.event === 'reauth') {
      receive({ event: meta.event })
    }
  }, signal)
}
