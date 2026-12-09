/**
 * 账号池 · 整池任务与行操作（从 AccountsPage.vue 拆出，§5「入口文件 <700 行」）。
 *
 * 页面传入行数据、重载、启动后台任务和删除回调；这里只负责确认弹窗、请求和 Toast。
 * 「编辑」「详情」是页面内抽屉，仍由页面处理。
 */
import { getCurrentInstance, onActivated, onBeforeUnmount, onDeactivated, watch, type Ref } from 'vue'
import { useConfirm, useToast } from '@/composables'
import { failureText } from '@/utils/error'
import { fmtInt } from '@/utils/format'
import { jobSnapshotFrom, openXingchiSite, redeemAccount, resumeXingchiAccount, rewardCount, rewardReasonText, startCheckinAll, startRedeemAll } from '@/api/xingchi'
import { useI18n } from '@/i18n'
import {
  catTravelBatchAsync,
  deleteAccount,
  growthRunAsync,
  healthCheckAccount,
  healthCheckBatch,
  patchAccount,
  refreshAccount,
  refreshBatch,
  runAccountTask,
  type AccountJobSnapshot,
  type AccountRow,
} from '@/api/accounts'

export interface AccountActionDeps {
  /** 当前平台的全部行（未筛选）。 */
  rows: Readonly<Ref<AccountRow[]>>
  load: () => Promise<void>
  startJob: (snapshot: AccountJobSnapshot, options?: { rewardContext?: () => boolean }) => void
  /** Capture whether another page job has attached before a reward POST reply. */
  captureJobStart?: () => () => boolean
  /** 删除成功后：关详情、清选择（不含重载，重载由这里调用 load）。 */
  onDeleted: (id: number) => void
  scope?: () => string
  storagePlatform?: () => string
}

/** 行操作键（不含页面自己处理的 edit / detail）。 */
export type AccountRowActionKey = 'refresh' | 'check' | 'enable' | 'disable' | 'checkin' | 'redeem' | 'open-site' | 'resume' | 'delete'

export function useAccountActions(deps: AccountActionDeps) {
  const toast = useToast()
  const confirm = useConfirm()
  const { t } = useI18n()
  let rewardRevision = 0
  let rewardActive = true
  const rewardPending = new Set<string>()
  function invalidateRewardContext(): void { rewardRevision += 1; rewardPending.clear() }
  if (getCurrentInstance()) {
    onDeactivated(() => { rewardActive = false; invalidateRewardContext() })
    onActivated(() => { rewardActive = true })
    onBeforeUnmount(() => { rewardActive = false; invalidateRewardContext() })
    watch(() => deps.scope?.(), invalidateRewardContext, { flush: 'sync' })
  }
  function rewardContext(): () => boolean {
    const revision = rewardRevision
    const scope = deps.scope?.()
    return () => rewardActive && rewardRevision === revision && deps.scope?.() === scope
  }
  function rewardAccounts(): AccountRow[] {
    if (!rewardActive) return []
    if (deps.storagePlatform && deps.storagePlatform() !== 'xingchi') return []
    return deps.rows.value.filter((row) => row.platform === 'xingchi' && row.status === 'active')
  }

  async function refreshAll(): Promise<void> {
    const total = deps.rows.value.length
    if (!total) {
      toast.warning(t('page.accounts.refreshNone'))
      return
    }
    const ok = await confirm({
      title: t('page.accounts.refreshTitle', { count: total }),
      message: t('page.accounts.refreshBody'),
      okText: t('page.accounts.refreshOk'),
    })
    if (!ok) return
    try {
      deps.startJob(await refreshBatch())
    } catch (error) {
      toast.error(failureText(t('page.accounts.refreshFailed'), error))
    }
  }

  async function checkAll(): Promise<void> {
    const ids = deps.rows.value.map((row) => row.id)
    if (!ids.length) {
      toast.warning(t('page.accounts.checkNone'))
      return
    }
    const ok = await confirm({
      title: t('page.accounts.checkTitle', { count: ids.length }),
      message: t('page.accounts.checkBody'),
      okText: t('page.accounts.checkOk'),
    })
    if (!ok) return
    try {
      deps.startJob(await healthCheckBatch(ids))
    } catch (error) {
      toast.error(failureText(t('page.accounts.checkFailed'), error))
    }
  }

  async function runGrowth(): Promise<void> {
    // 成长接口遇到非 WorkBuddy 账号返回 400（data-scoping D2）：只提交本身支持成长任务的已启用账号。
    const ids = deps.rows.value
      .filter((row) => row.statusKey === 'active' && row.features.growth)
      .map((row) => row.id)
    if (!ids.length) {
      toast.warning(t('page.accounts.growthNone'))
      return
    }
    const ok = await confirm({
      title: t('page.accounts.growthTitle'),
      message: t('page.accounts.growthBody'),
      okText: t('page.accounts.growthOk'),
    })
    if (!ok) return
    try {
      deps.startJob(await growthRunAsync(ids))
    } catch (error) {
      toast.error(failureText(t('page.accounts.growthFailed'), error))
    }
  }

  async function runCatTravel(): Promise<void> {
    const ok = await confirm({
      title: t('page.accounts.catTitle'),
      message: t('page.accounts.catBody'),
      okText: t('page.accounts.growthOk'),
    })
    if (!ok) return
    try {
      // 不传 ids：后端只处理当前作用域内的 WorkBuddy 账号。
      deps.startJob(await catTravelBatchAsync())
    } catch (error) {
      toast.error(failureText(t('page.accounts.catFailed'), error))
    }
  }

  async function refreshOne(row: AccountRow): Promise<void> {
    try {
      const result = await refreshAccount(row.id)
      toast.success(t('page.accounts.refreshedOne', { name: row.name, remain: fmtInt(result.balance_remain) }))
      await deps.load()
    } catch (error) {
      toast.error(failureText(t('page.accounts.refreshOne', { name: row.name }), error))
    }
  }

  async function checkOne(row: AccountRow): Promise<void> {
    try {
      deps.startJob(await healthCheckAccount(row.id))
    } catch (error) {
      toast.error(failureText(t('page.accounts.checkOne', { name: row.name }), error))
    }
  }

  async function toggleOne(row: AccountRow, enable: boolean): Promise<void> {
    const title = enable
      ? t('page.accounts.toggleTitleEnable', { name: row.name })
      : t('page.accounts.toggleTitleDisable', { name: row.name })
    const ok = await confirm({
      title,
      message: enable ? t('page.accounts.toggleBodyEnable') : t('page.accounts.toggleBodyDisable'),
      okText: enable ? t('page.accounts.actEnable') : t('page.accounts.actDisable'),
      danger: !enable,
    })
    if (!ok) return
    try {
      await patchAccount(row.id, { status: enable ? 'active' : 'disabled' })
      toast.success(
        enable
          ? t('page.accounts.toggledEnable', { name: row.name })
          : t('page.accounts.toggledDisable', { name: row.name }),
      )
      await deps.load()
    } catch (error) {
      toast.error(failureText(title, error))
    }
  }

  async function checkinOne(row: AccountRow): Promise<void> {
    const xingchi = row.platform === 'xingchi'
    const pendingKey = 'checkin:' + row.id
    if (xingchi && !rewardActive) return
    if (xingchi && rewardPending.has(pendingKey)) return
    const isCurrent = rewardContext()
    if (xingchi) rewardPending.add(pendingKey)
    try {
      const result = await runAccountTask(row.id, 'checkin')
      if (xingchi && !isCurrent()) return
      if (result.supported === false) {
        toast.warning(result.reason || t('page.accounts.checkinUnsupported'))
      } else if (result.ok) {
        toast.success(
          t('page.accounts.checkinDone', {
            name: row.name,
            summary: result.summary ? t('page.accounts.checkinSummary', { summary: result.summary }) : '',
          }),
        )
      } else {
        toast.error(
          t('page.accounts.checkinFailed', {
            reason: result.summary || result.reason || t('page.accounts.authUnknownReason'),
          }),
        )
      }
      await deps.load()
    } catch (error) {
      if (xingchi && !isCurrent()) return
      toast.error(failureText(t('page.accounts.checkinOne', { name: row.name }), error))
    } finally {
      if (xingchi && isCurrent()) rewardPending.delete(pendingKey)
    }
  }

  async function checkinAll(): Promise<void> {
    const total = rewardAccounts().length
    if (!total) { toast.warning(t('page.accounts.rewardCheckinNoneRows')); return }
    if (rewardPending.has('checkin-all')) return
    rewardPending.add('checkin-all')
    const isCurrent = rewardContext()
    const canAttach = deps.captureJobStart?.() ?? (() => true)
    try {
      const snapshot = jobSnapshotFrom(await startCheckinAll(), t('page.accounts.toolbarCheckinAll'))
      if (!isCurrent() || !canAttach()) return
      if (!snapshot) { toast.error(t('page.accounts.jobNoId')); return }
      deps.startJob(snapshot, { rewardContext: isCurrent })
    } catch (error) {
      if (isCurrent() && canAttach()) toast.error(failureText(t('page.accounts.rewardCheckinAllFailed'), error))
    } finally { if (isCurrent()) rewardPending.delete('checkin-all') }
  }

  async function redeemAll(): Promise<void> {
    const total = rewardAccounts().length
    if (!total) { toast.warning(t('page.accounts.rewardRedeemNoneRows')); return }
    if (rewardPending.has('redeem-all')) return
    rewardPending.add('redeem-all')
    const isCurrent = rewardContext()
    const canAttach = deps.captureJobStart?.() ?? (() => true)
    try {
      const confirmed = await confirm({ title: t('page.accounts.rewardRedeemAllTitle', { count: total }),
        message: t('page.accounts.rewardRedeemAllBody'), okText: t('page.accounts.rewardRedeemAllOk') })
      if (!confirmed || !isCurrent() || !canAttach()) return
      const snapshot = jobSnapshotFrom(await startRedeemAll({ draw: true, box: true }), t('page.accounts.toolbarRedeemAll'))
      if (!isCurrent() || !canAttach()) return
      if (!snapshot) { toast.error(t('page.accounts.jobNoId')); return }
      deps.startJob(snapshot, { rewardContext: isCurrent })
    } catch (error) {
      if (isCurrent() && canAttach()) toast.error(failureText(t('page.accounts.rewardRedeemAllFailed'), error))
    } finally { if (isCurrent()) rewardPending.delete('redeem-all') }
  }

  async function redeemOne(row: AccountRow): Promise<void> {
    if (row.platform !== 'xingchi' || !rewardActive) return
    const key = 'redeem:' + row.id
    if (rewardPending.has(key)) return
    rewardPending.add(key)
    const isCurrent = rewardContext()
    try {
      const result = await redeemAccount(row.id)
      if (!isCurrent()) return
      const drawn = rewardCount(result?.drawn)
      const boxes = rewardCount(result?.boxes)
      const reason = rewardReasonText(result?.reason_code, t)
      if (result?.ok !== true) {
        toast.error(reason
          ? t('page.accounts.rewardRedeemOneFailedReason', { name: row.name, reason })
          : t('page.accounts.rewardRedeemOneFailed', { name: row.name }))
      } else if (drawn === 0 && boxes === 0) {
        toast.info(reason
          ? t('page.accounts.rewardRedeemOneNothingReason', { name: row.name, reason })
          : t('page.accounts.rewardRedeemOneNothing', { name: row.name }))
      } else {
        toast.success(t('page.accounts.rewardRedeemOneDone', { name: row.name, drawn: drawn ?? '—', boxes: boxes ?? '—' }))
      }
      await deps.load()
    } catch {
      if (isCurrent()) toast.error(t('page.accounts.rewardRedeemOneFailed', { name: row.name }))
    } finally { if (isCurrent()) rewardPending.delete(key) }
  }

  async function resumeOne(row: AccountRow): Promise<void> {
    if (row.platform !== 'xingchi') return
    const key = 'resume:' + row.id
    if (rewardPending.has(key)) return
    rewardPending.add(key)
    const isCurrent = rewardContext()
    try {
      const result = await resumeXingchiAccount(row.id)
      if (!isCurrent()) return
      if (result?.ok !== true) {
        toast.error(t('page.accounts.resumeFailed', { name: row.name }))
      } else {
        toast.success(t('page.accounts.resumeDone', { name: row.name }))
      }
      await deps.load()
    } catch (error) {
      if (isCurrent()) toast.error(failureText(t('page.accounts.resumeOne', { name: row.name }), error))
    } finally { if (isCurrent()) rewardPending.delete(key) }
  }

  async function openSite(row: AccountRow): Promise<void> {
    if (row.platform !== 'xingchi') return
    try {
      const result = await openXingchiSite(row.id)
      if (!result?.ok) {
        const reason = String(result?.error || t('page.accounts.openSiteFailed'))
        toast.error(failureText(t('page.accounts.openSite'), new Error(reason)))
        return
      }
      toast.success(t(result.prefilled ? 'page.accounts.openSitePrefilled' : 'page.accounts.openSiteDone'))
    } catch (error) {
      toast.error(failureText(t('page.accounts.openSite'), error))
    }
  }

  async function removeOne(row: AccountRow): Promise<void> {
    const ok = await confirm({
      title: t('page.accounts.deleteOneTitle', { name: row.name }),
      message: t('page.accounts.deleteOneBody'),
      okText: t('common.delete'),
      danger: true,
    })
    if (!ok) return
    try {
      await deleteAccount(row.id)
      toast.success(t('page.accounts.deletedOne', { name: row.name }))
      deps.onDeleted(row.id)
      await deps.load()
    } catch (error) {
      toast.error(failureText(t('page.accounts.deleteOneTitle', { name: row.name }), error))
    }
  }

  async function runRowAction(row: AccountRow, key: string): Promise<boolean> {
    if (key === 'refresh') await refreshOne(row)
    else if (key === 'check') await checkOne(row)
    else if (key === 'enable' || key === 'disable') await toggleOne(row, key === 'enable')
    else if (key === 'checkin') await checkinOne(row)
    else if (key === 'redeem') await redeemOne(row)
    else if (key === 'open-site') await openSite(row)
    else if (key === 'resume') await resumeOne(row)
    else if (key === 'delete') await removeOne(row)
    else return false
    return true
  }

  return { refreshAll, checkAll, runGrowth, runCatTravel, checkinAll, redeemAll, runRowAction, rewardPending }
}
