/** One observer per account page; updates only the injected leaf state. */
import { onActivated, onBeforeUnmount, onDeactivated, onMounted, watch, type InjectionKey, type Ref } from 'vue'
import { ApiError } from '@/api/http'
import { observeXingchiInflight, type InflightSnapshot } from '@/api/xingchi-inflight'
import type { XingchiMetersSnapshot } from '@/api/xingchi-meters'

export type { InflightSnapshot } from '@/api/xingchi-inflight'
export type { XingchiMetersSnapshot } from '@/api/xingchi-meters'
export const XINGCHI_INFLIGHT: InjectionKey<Readonly<Ref<InflightSnapshot | null>>> = Symbol('xingchi-inflight')

export function useXingchiInflight(
  enabled: Readonly<Ref<boolean>>,
  selector: () => string,
  receive: (snapshot: InflightSnapshot | null) => void,
  receiveMeters?: (snapshot: XingchiMetersSnapshot | null) => void,
): void {
  let mounted = false
  let active = true
  let controller: AbortController | null = null
  let retry: ReturnType<typeof setTimeout> | null = null
  let failures = 0
  let stoppedByServer = false

  const eligible = () => mounted && active && enabled.value && !document.hidden && navigator.onLine !== false
  function stop(): void {
    if (retry !== null) clearTimeout(retry)
    retry = null
    const previous = controller
    controller = null
    previous?.abort()
    receive(null)
    receiveMeters?.(null)
  }
  function finish(current: AbortController, renew = false, delayOverride?: number): void {
    if (controller !== current) return
    controller = null
    current.abort()
    receive(null)
    receiveMeters?.(null)
    if (!eligible() || stoppedByServer) return
    const delay = delayOverride ?? (renew ? 250 : Math.min(30_000, 1000 * 2 ** Math.min(failures++, 5)))
    retry = setTimeout(() => { retry = null; connect() }, delay)
  }
  function connect(): void {
    if (!eligible() || controller || retry !== null || stoppedByServer) return
    const current = new AbortController()
    const scope = selector()
    // Revisions belong to a process/stream. A restarted backend may begin at 0.
    let revision = -1
    let metersRevision = ''
    controller = current
    void observeXingchiInflight((event) => {
      if (controller !== current || !eligible() || selector() !== scope) return
      if (event.event === 'inflight') {
        if (event.snapshot.revision <= revision) return
        revision = event.snapshot.revision
        failures = 0
        receive(event.snapshot)
      } else if (event.event === 'meters') {
        if (event.snapshot.revision === metersRevision) return
        metersRevision = event.snapshot.revision
        failures = 0
        receiveMeters?.(event.snapshot)
      } else if (event.event === 'draining') {
        // Backend restart/drain is transient: retry with a bounded delay so a
        // page left open across a restart recovers by itself.
        finish(current, false, 30_000)
      } else {
        finish(current, event.event === 'reauth')
      }
    }, current.signal).catch((error: unknown) => {
      if (controller !== current) return
      if (error instanceof ApiError && (error.status === 401 || error.status === 403)) stoppedByServer = true
    }).finally(() => finish(current))
  }
  function resume(): void {
    stop()
    stoppedByServer = false
    failures = 0
    connect()
  }
  function visibility(): void { if (document.hidden) stop(); else resume() }
  function offline(): void { stop() }
  watch([enabled, selector], resume, { flush: 'sync' })
  onMounted(() => {
    mounted = true
    document.addEventListener('visibilitychange', visibility)
    window.addEventListener('online', resume)
    window.addEventListener('offline', offline)
    connect()
  })
  onActivated(() => { if (!active) { active = true; resume() } })
  onDeactivated(() => { active = false; stop() })
  onBeforeUnmount(() => {
    mounted = false
    stop()
    document.removeEventListener('visibilitychange', visibility)
    window.removeEventListener('online', resume)
    window.removeEventListener('offline', offline)
  })
}
