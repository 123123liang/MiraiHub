import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, shallowRef, watch, type Ref } from 'vue'
import { getRewardStatus, normalizeRewardItems, toRewardCells, type XingchiRewardStatusItem } from '@/api/xingchi'
import { isAbortError } from '@/api/http'
import type { Translate } from '@/i18n'

/** Independent optional reads. Page load/revisit owns scheduling; reward reads never gate it. */
export function useXingchiRewards(enabled: Readonly<Ref<boolean>>, scope: Readonly<Ref<string>>, translate: Translate) {
  const items = shallowRef<XingchiRewardStatusItem[]>([])
  const loading = ref(false)
  const failed = ref(false)
  const stale = ref(false)
  let active = true
  let controller: AbortController | null = null
  function cancel(): void {
    controller?.abort()
    controller = null
    loading.value = false
    stale.value = items.value.length > 0
  }
  function reset(): void {
    cancel()
    items.value = []
    failed.value = false
    stale.value = false
  }
  async function load(): Promise<void> {
    cancel()
    if (!enabled.value) { reset(); return }
    if (!active) return
    const current = new AbortController()
    const currentScope = scope.value
    controller = current
    loading.value = true
    failed.value = false
    const isCurrent = () => controller === current && active && enabled.value && scope.value === currentScope
    try {
      const payload = await getRewardStatus({}, current.signal)
      if (!isCurrent()) return
      items.value = normalizeRewardItems<XingchiRewardStatusItem>(payload)
      stale.value = false
    } catch (error) {
      if (!isCurrent() || isAbortError(error)) return
      failed.value = true
      stale.value = items.value.length > 0
    } finally {
      if (controller === current) { controller = null; loading.value = false }
    }
  }
  watch(() => [enabled.value, scope.value] as const, reset, { flush: 'sync' })
  onDeactivated(() => { active = false; cancel() })
  onActivated(() => { active = true })
  onBeforeUnmount(() => { active = false; cancel() })
  const cells = computed(() => toRewardCells(items.value, translate, stale.value))
  return { items, loading, failed, stale, cells, load, cancel, reset }
}
