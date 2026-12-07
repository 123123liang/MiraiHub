/** One observer per account page; updates only the injected leaf state. */
import { onActivated, onBeforeUnmount, onDeactivated, onMounted, watch, type InjectionKey, type Ref } from 'vue'
import { ApiError } from '@/api/http'
import { observeXingchiInflight, type InflightSnapshot } from '@/api/xingchi-inflight'

export type { InflightSnapshot } from '@/api/xingchi-inflight'
export const XINGCHI_INFLIGHT: InjectionKey<Readonly<Ref<InflightSnapshot | null>>> = Symbol('xingchi-inflight')

export function useXingchiInflight(
  enabled: Readonly<Ref<boolean>>,
  selector: () => string,
  receive: (snapshot: InflightSnapshot | null) => void,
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
  }
  function finish(current: AbortController, renew = false): void {
    if (controller !== current) return
    controller = null
    current.abort()
    receive(null)
    if (!eligible() || stoppedByServer) return
    const delay = renew ? 250 : Math.min(30_000, 1000 * 2 ** Math.min(failures++, 5))
    retry = setTimeout(() => { retry = null; connect() }, delay)
  }
  function connect(): void {
    if (!eligible() || controller || retry !== null || stoppedByServer) return
    const current = new AbortController()
    const scope = selector()
    // Revisions belong to a process/stream. A restarted backend may begin at 0.
    let revision = -1
    controller = current
    void observeXingchiInflight((event) => {
      if (controller !== current || !eligible() || selector() !== scope) return
      if (event.event === 'inflight') {
        if (event.snapshot.revision <= revision) return
        revision = event.snapshot.revision
        failures = 0
        receive(event.snapshot)
      } else {
        if (event.event === 'draining') stoppedByServer = true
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
