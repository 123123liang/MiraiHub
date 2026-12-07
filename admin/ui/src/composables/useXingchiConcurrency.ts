import { onActivated, onBeforeUnmount, onDeactivated, ref, watch, type Ref } from 'vue'
import { applyXingchiAccountConcurrency, concurrencyApplyText, concurrencyReceiptText, concurrencyView,
  getXingchiConcurrency, parseConcurrencyInput, saveXingchiBaseConcurrency, type XingchiConcurrencyField } from '@/api/xingchi'
import { isAbortError } from '@/api/http'
import type { Translate } from '@/i18n'
import { failureText } from '@/utils/error'

interface ConcurrencyToast {
  success(text: string): unknown
  warning(text: string): unknown
  error(text: string): unknown
}

/** Settings have their own request lifetime, independent from account/reward/job loading. */
export function useXingchiConcurrency(enabled: Readonly<Ref<boolean>>, scope: Readonly<Ref<string>>, t: Translate, toast: ConcurrencyToast) {
  const busy = ref(false)
  let active = true
  let controller: AbortController | null = null

  function cancel(): void {
    controller?.abort()
    controller = null
    busy.value = false
  }

  async function edit(field: XingchiConcurrencyField): Promise<void> {
    if (!enabled.value || !active || busy.value) return
    const current = new AbortController(), currentScope = scope.value
    controller = current
    busy.value = true
    const isCurrent = () => controller === current && active && enabled.value && scope.value === currentScope
    const isBase = field === 'base_inflight'
    const label = t(isBase ? 'page.accounts.baseConcurrencySetting' : 'page.accounts.concurrencySetting')
    try {
      const receipt = await getXingchiConcurrency(current.signal)
      if (!isCurrent()) return
      const view = concurrencyView(receipt, field)
      const raw = window.prompt(t(isBase ? 'page.accounts.baseConcurrencyPrompt' : 'page.accounts.concurrencyPrompt', {
        receipt: concurrencyReceiptText(receipt, field, t),
        rule: t('page.accounts.concurrencyRule'),
      }), String(view.configured ?? view.reported ?? (isBase ? 4 : 10)))
      if (raw === null || !isCurrent()) return
      const value = parseConcurrencyInput(raw)
      if (value === null) {
        toast.warning(t('page.accounts.concurrencyBadValue'))
        return
      }
      const result = await (isBase ? saveXingchiBaseConcurrency : applyXingchiAccountConcurrency)(value, current.signal)
      if (!isCurrent()) return
      if (result?.ok !== true) throw new Error(t('page.accounts.concurrencyUnconfirmed'))
      const saved = concurrencyView(result, field)
      const text = t('page.accounts.concurrencySaved', { label,
        receipt: concurrencyReceiptText(result, field, t),
        applied: concurrencyApplyText(result, field, t),
      })
      const complete = saved.configured !== null && saved.effective !== null
        && saved.configured === saved.effective && saved.environment.length === 0
        && saved.clearedOverrides !== null && saved.appliedToAll === !isBase
        && (!isBase || saved.clearedOverrides === 0)
      if (complete) toast.success(text)
      else toast.warning(text)
    } catch (error) {
      if (isCurrent() && !isAbortError(error)) toast.error(failureText(label, error))
    } finally {
      if (controller === current) { controller = null; busy.value = false }
    }
  }

  watch(() => [enabled.value, scope.value] as const, cancel, { flush: 'sync' })
  onDeactivated(() => { active = false; cancel() })
  onActivated(() => { active = true })
  onBeforeUnmount(() => { active = false; cancel() })
  return { busy, edit, cancel }
}
