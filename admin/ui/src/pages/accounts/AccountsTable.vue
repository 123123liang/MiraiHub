<script setup lang="ts">
import TitleTip from '@/components/base/TitleTip.vue'
import AccountInflightBadge from './AccountInflightBadge.vue'
import AccountBalanceMeter from './AccountBalanceMeter.vue'

/**
 * 账号池 · 表格（AccountsPage 拆分，10-visual-refresh §1.5 / §5）。
 *
 * 只负责「怎么画」：列定义、单元格、批量条、空状态；数据、筛选、排序状态都由页面传进来，
 * 行操作 / 批量操作以事件抛回页面处理（页面统一做确认、请求、刷新）。
 *
 * 视觉要点（第 1 轮审查 P1-5 / P1-2）：
 *   · 账号列 ≥ 280px，主行是名称（500 字重），副行 12px：**只有 UID 用等宽**，域名用 sans 灰字，
 *     不再把「令牌 N 天」塞进副行（有令牌的平台单独一列），保证一行不折三行；
 *   · 状态列「圆点 + 文字」，已禁用是灰色，冷却 / 熔断是琥珀，可用是绿；
 *   · 余额 Meter 只有余额紧张（<20% / <5%）才着色，其余中性灰。
 */
import { computed, h, nextTick, onBeforeUnmount, onMounted, ref, watch, type VNodeChild } from 'vue'
import {
  Btn,
  DataTable,
  Empty,
  Meter,
  RowActions,
  StatusDot,
  type RowAction,
  type SorterPayload,
  type TableColumn,
  type TableRow,
} from '@/components'
import { Inbox } from 'lucide-vue-next'
import { FMT_EMPTY, fmtCredit, fmtFullTime, fmtInt } from '@/utils/format'
import { useI18n } from '@/i18n'
import type { AccountRow } from '@/api/accounts'
import { toRewardCell, type RewardCellView } from '@/api/xingchi'
import type { BulkAction } from './types'

const props = withDefaults(
  defineProps<{
    rows: AccountRow[]
    total: number
    page: number
    pageSize: number
    loading?: boolean
    /** 第 5 轮：二次进入的静默刷新（DataTable `refreshing`：保留旧数据，只在工具栏转小圈）。 */
    refreshing?: boolean
    /** useTableQuery 的排序状态：id / name / credits / last_used。 */
    sortBy: string
    sortOrder: 'asc' | 'desc' | ''
    /** 任一账号 token_supported 时追加「令牌」列。 */
    showToken?: boolean
    browserLoginAllowed?: boolean
    showReward?: boolean
    /** 星驰列集：并发/额度/无到期/邮箱主显示。 */
    xingchi?: boolean
    rewardCells?: Map<number, RewardCellView>
    hasFilters?: boolean
    bulkBusy?: boolean
  }>(),
  { loading: false, refreshing: false, showToken: false, showReward: false, xingchi: false, hasFilters: false, bulkBusy: false },
)

const emit = defineEmits<{
  (event: 'update:page', page: number): void
  (event: 'update:pageSize', size: number): void
  (event: 'sorter', sorter: SorterPayload | null): void
  (event: 'action', row: AccountRow, key: string): void
  (event: 'bulk', action: BulkAction, ids: number[]): void
  (event: 'exportSelected', ids: number[]): void
  (event: 'resetFilters'): void
  (event: 'add'): void
  (event: 'reload'): void
}>()

const { t } = useI18n()

/* ------------------------------ 排序 ------------------------------ */

const SORT_STATE_KEY: Record<string, string> = {
  name: 'name',
  balance: 'credits',
  today: 'today_credits',
  reward: 'reward',
  inflight: 'inflight',
  lastUsed: 'last_used',
}

function sortOrderOf(stateKey: string): 'ascend' | 'descend' | false {
  if (props.sortBy !== stateKey) return false
  if (props.sortOrder === 'asc') return 'ascend'
  if (props.sortOrder === 'desc') return 'descend'
  return false
}

/* ------------------------------ 单元格 ------------------------------ */

function renderAccount(row: TableRow): VNodeChild {
  const item = row as AccountRow
  const disabled = item.statusKey === 'disabled'
  if (props.xingchi) {
    // 星驰：邮箱主显示、#id 副显示；并发独立列，不再挤在账号格。
    const email = item.name || ('#' + item.id)
    return h('div', { class: ['acc-cell', disabled ? 'is-disabled' : ''] }, [
      h('div', { class: 'acc-cell__main' }, [
        h(TitleTip, { content: email }, { default: () => h(
          'button',
          { type: 'button', class: 'acc-cell__name', onClick: () => emit('action', item, 'detail') },
          email,
        ) }),
      ]),
      h('span', { class: 'acc-cell__sub' }, [
        h('span', { class: 'acc-cell__id mono' }, '#' + item.id),
      ]),
    ])
  }
  const sub: VNodeChild[] = []
  sub.push(h(TitleTip, { content: String((item.uid || '') ?? '') }, { default: () => h('span', { class: 'acc-cell__uid mono' }, item.uidMasked || FMT_EMPTY) }))
  if (item.domain) {
    sub.push(h('span', { class: 'acc-cell__sep', 'aria-hidden': 'true' }, '·'))
    sub.push(h(TitleTip, { content: String((item.domain) ?? '') }, { default: () => h('span', { class: 'acc-cell__domain' }, item.domain) }))
  }
  return h('div', { class: ['acc-cell', disabled ? 'is-disabled' : ''] }, [
    h('div', { class: 'acc-cell__main' }, [
      h(TitleTip, { content: String((item.name) ?? '') }, { default: () => h(
        'button',
        { type: 'button', class: 'acc-cell__name', onClick: () => emit('action', item, 'detail') },
        item.name,
      ) }),
    ]),
    h('span', { class: 'acc-cell__sub' }, sub),
  ])
}

function renderStatus(row: TableRow): VNodeChild {
  const item = row as AccountRow
  return h(TitleTip, { content: String((item.statusTitle) ?? '') }, { default: () => h('span', { class: 'acc-status' }, [
    h(StatusDot, { tone: item.statusTone, label: item.statusLabel }),
  ]) })
}

function renderInflight(row: TableRow): VNodeChild {
  const item = row as AccountRow
  return h(AccountInflightBadge, {
    accountId: item.id,
    inflight: item.inflight,
    inflightLimit: item.inflightLimit,
    variant: 'column',
  })
}

function renderBalance(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (props.xingchi) {
    const parts = [item.balanceTitle || fmtInt(item.balanceRemain)]
    if (item.balanceSyncedAt) {
      parts.push(t('page.accounts.balanceSyncedAt', { time: fmtFullTime(item.balanceSyncedAt) }))
    }
    if (item.balanceEstimated) parts.push(t('page.accounts.estimated'))
    return h(AccountBalanceMeter, {
      text: item.balanceUnknown ? FMT_EMPTY : fmtInt(item.balanceRemain),
      value: item.balanceRemain,
      max: maxBalance.value,
      scaleCh: maxBalanceChars.value,
      scalePx: balanceScalePx.value,
      title: parts.join(' · '),
      unknown: item.balanceUnknown,
    })
  }
  return h(TitleTip, { content: String((item.balanceTitle) ?? '') }, { default: () => h('div', { class: 'acc-balance' }, [
    h('span', { class: 'acc-balance__text tnum' }, [
      h('span', { class: item.statusKey === 'disabled' ? 'acc-muted-num' : 'acc-strong' }, fmtInt(item.balanceRemain)),
      h('span', { class: 'acc-balance__total' }, ' / ' + fmtInt(item.balanceTotal)),
    ]),
    h(Meter, {
      value: item.balancePct,
      tone: item.balanceTone,
      height: 4,
      ariaLabel: t('page.accounts.balanceAria', { name: item.name }),
    }),
  ]) })
}

/** 星驰余额条的比例尺：当前页最长数字（同一列的十条等长）。 */
const maxBalance = computed(() => {
  let max = 0
  for (const row of props.rows ?? []) {
    if (!row.balanceUnknown && Number.isFinite(row.balanceRemain)) max = Math.max(max, row.balanceRemain)
  }
  return max
})

const maxBalanceChars = computed(() => {
  let chars = 1
  for (const row of props.rows ?? []) {
    if (row.balanceUnknown || !Number.isFinite(row.balanceRemain)) continue
    chars = Math.max(chars, fmtInt(row.balanceRemain).length)
  }
  return chars
})

const maxBalanceText = computed(() => fmtInt(maxBalance.value))
const balanceMeasureRef = ref<HTMLElement | null>(null)
const balanceScalePx = ref(0)

function measureBalanceScale(): void {
  const width = balanceMeasureRef.value?.getBoundingClientRect().width ?? 0
  if (Number.isFinite(width) && width > 0) balanceScalePx.value = Math.ceil(width)
}

watch(() => [maxBalanceText.value, props.rows] as const, () => { void nextTick(measureBalanceScale) })

/** 设备号列：等宽、可复制、超长省略（MAC 只有 17 字符，不会真的省）。 */
function renderDevice(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.deviceId) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(
    TitleTip,
    { content: item.deviceSource ? item.deviceId + ' · ' + item.deviceSource : item.deviceId },
    { default: () => h('span', { class: 'mono' }, item.deviceId) },
  )
}

function renderToday(row: TableRow): VNodeChild {
  const item = row as AccountRow
  const zero = item.todayCredits <= 0 && item.todayRequests <= 0
  if (zero) return h('span', { class: 'acc-faint tnum' }, FMT_EMPTY)
  const source = item.todaySource === 'site'
    ? t('page.accounts.todaySourceSite')
    : item.todaySource === 'site+local'
      ? t('page.accounts.todaySourceMixed')
      : item.todaySource === 'local' ? t('page.accounts.todaySourceLocal') : ''
  const title = t('page.accounts.todayTitleFull', {
    count: fmtInt(item.todayRequests), failed: fmtInt(item.todayFailed),
  }) + (source ? ' · ' + source : '')
  return h(TitleTip, { content: String(title ?? '') }, { default: () => h(
    'span',
    { class: 'acc-today tnum' },
    fmtCredit(item.todayCredits),
  ) })
}

function renderReward(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (item.platform !== 'xingchi') return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  const cell = props.rewardCells?.get(item.id) ?? toRewardCell(null, t)
  // 只渲染签到 chip；券/盒已移到额度列，奖励日志已在行操作。title 保留完整诊断。
  return h('div', { class: ['acc-reward', 'is-' + cell.state], title: cell.title }, [
    h('span', { class: ['acc-reward__chip', 'is-' + cell.state] }, cell.checkinText),
  ])
}

/** 星驰额度：现有/累计 · 距下一张；今日档位/下一档 · 距下一档。 */
function renderQuota(row: TableRow): VNodeChild {
  const item = row as AccountRow
  const q = item.quota
  if (!q) return h('div', { class: 'acc-quota' }, [h('span', { class: 'acc-faint' }, FMT_EMPTY)])
  const compact = (value: number | null): string => value === null || !Number.isFinite(value)
    ? FMT_EMPTY : String(Math.round(value))
  const ticketsKnown = q.ticketsKnown
  const available = !ticketsKnown || q.tickets === null ? FMT_EMPTY : fmtInt(q.tickets)
  const total = !ticketsKnown ? FMT_EMPTY : fmtInt(q.ticketsTotal)
  const ticketGap = !ticketsKnown ? FMT_EMPTY : compact(q.ticketGap)
  const first = ticketsKnown
    ? h('div', { class: 'acc-quota__line' }, [
        h('span', { class: 'acc-quota__label' }, t('page.accounts.quotaTickets', { available, total })),
        q.ticketPending
          ? h('span', { class: 'acc-quota__gap is-warn' }, t('page.accounts.quotaTicketPending'))
          : h('span', { class: 'acc-quota__gap' }, t('page.accounts.quotaGap', { gap: ticketGap })),
      ])
    : h('div', { class: 'acc-quota__line' }, [
        h('span', { class: 'acc-quota__label' }, FMT_EMPTY),
        h('span', { class: 'acc-quota__gap' }, FMT_EMPTY),
      ])
  const second = !q.tierKnown
    ? h('div', { class: 'acc-quota__line' }, [h('span', { class: 'acc-quota__label' }, FMT_EMPTY)])
    : q.tierMaxed
      ? h('div', { class: 'acc-quota__line' }, [
          h('span', { class: 'acc-quota__label' }, t('page.accounts.quotaTierMax')),
        ])
      : h('div', { class: 'acc-quota__line' }, [
          h('span', { class: 'acc-quota__label' }, t('page.accounts.quotaTier', {
            spent: compact(q.spent), next: compact(q.nextTierSpend),
          })),
          h('span', { class: 'acc-quota__gap' }, t('page.accounts.quotaGap', {
            gap: compact(q.tierGap),
          })),
        ])
  const observed = q.observedAt ? fmtFullTime(q.observedAt) : FMT_EMPTY
  const boxes = !ticketsKnown || q.boxes === null ? FMT_EMPTY : fmtInt(q.boxes)
  const lotteryReset = q.lotteryResetAt ? fmtFullTime(q.lotteryResetAt) : FMT_EMPTY
  const welfareReset = q.welfareResetAt ? fmtFullTime(q.welfareResetAt) : FMT_EMPTY
  const title = [
    t('page.accounts.quotaTitle', {
      available, total, used: ticketsKnown ? fmtInt(q.ticketsUsed) : FMT_EMPTY, boxes,
      gap: ticketsKnown && q.ticketGap !== null ? fmtCredit(q.ticketGap) : FMT_EMPTY,
      tierGap: q.tierKnown && q.tierGap !== null ? fmtCredit(q.tierGap) : FMT_EMPTY,
      observed,
    }),
    t('page.accounts.quotaResetTitle', { lottery: lotteryReset, welfare: welfareReset }),
    q.estimated ? t('page.accounts.estimated') : '',
  ].filter(Boolean).join(' · ')
  return h(TitleTip, { content: title }, { default: () => h('div', { class: 'acc-quota' }, [first, second]) })
}

function renderExpire(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.expireAt) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(TitleTip, { content: String((fmtFullTime(item.expireAt)) ?? '') }, { default: () => h(
    'span',
    { class: 'acc-expire is-' + item.expireTone },
    item.expireText,
  ) })
}

function renderLastUsed(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.raw.last_used_at) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(TitleTip, { content: String((fmtFullTime(item.raw.last_used_at)) ?? '') }, { default: () => h('span', { class: 'acc-muted' }, item.lastUsedText) })
}

function renderNote(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.boundKeyName) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  return h(TitleTip, { content: String((item.note) ?? '') }, { default: () => h('span', { class: 'acc-note' }, item.boundKeyName) })
}

function renderToken(row: TableRow): VNodeChild {
  const item = row as AccountRow
  if (!item.raw.token_supported) return h('span', { class: 'acc-faint' }, FMT_EMPTY)
  const expired = item.raw.token_state === 'expired' || item.raw.renewal_state === 'expired'
  const expiring = item.raw.token_state === 'expiring' || item.raw.renewal_state === 'expiring'
  const days = item.raw.token_days_left
  const text =
    days === null || days === undefined
      ? item.raw.token_state || t('page.accounts.tokenUnknown')
      : t('page.accounts.tokenDays', { days })
  const title = t('page.accounts.tokenTitle', {
    text,
    renewal:
      item.raw.renewal_days_left === null || item.raw.renewal_days_left === undefined
        ? t('page.accounts.tokenUnknown')
        : t('page.accounts.tokenDays', { days: item.raw.renewal_days_left }),
  })
  return h(
    'span',
    { class: expired ? 'acc-expire is-danger' : expiring ? 'acc-expire is-warn' : 'acc-muted', title },
    text,
  )
}

function actionList(item: AccountRow): RowAction[] {
  const actions: RowAction[] = [
    { key: 'refresh', label: t('page.accounts.actRefresh') },
    { key: 'check', label: t('page.accounts.actCheck') },
    { key: 'edit', label: t('page.accounts.actEdit') },
    {
      key: item.status === 'active' ? 'disable' : 'enable',
      label: item.status === 'active' ? t('page.accounts.actDisable') : t('page.accounts.actEnable'),
    },
    { key: 'detail', label: t('page.accounts.actDetail') },
  ]
  if (item.features.checkin) actions.push({ key: 'checkin', label: t('page.accounts.actCheckin') })
  if (item.platform === 'xingchi') {
    actions.push({ key: 'redeem', label: t('page.accounts.actRedeem') })
    actions.push({ key: 'reward-log', label: t('page.accounts.actRewardLog') })
    if (props.browserLoginAllowed) actions.push({ key: 'relogin', label: t('page.accounts.actRelogin') })
    actions.push({ key: 'open-site', label: t('page.accounts.actOpenSite') })
    if (item.statusKey === 'parked') {
      actions.push({ key: 'resume', label: t('page.accounts.actResume') })
    }
  }
  actions.push({ key: 'delete', label: t('common.delete'), danger: true })
  return actions
}

function renderActions(row: TableRow): VNodeChild {
  const item = row as AccountRow
  return h(RowActions, {
    actions: actionList(item),
    // 星驰窄屏优先保住全部列：所有行操作收进「⋯」，列宽只留一个图标。
    max: compactActions.value ? 0 : 2,
    onSelect: (key: string) => emit('action', item, key),
  })
}

/** 表格容器宽度：账号列吃掉剩余空间，最小 100 后交给横向滚动。 */
const wrapRef = ref<HTMLElement | null>(null)
const wrapWidth = ref(0)
let resizeObserver: ResizeObserver | null = null

function measure(): void {
  const width = wrapRef.value?.clientWidth ?? 0
  if (Number.isFinite(width) && width > 0) wrapWidth.value = width
}

onMounted(() => {
  measure()
  void nextTick(measureBalanceScale)
  if (typeof ResizeObserver !== 'undefined' && wrapRef.value) {
    resizeObserver = new ResizeObserver(() => { measure(); measureBalanceScale() })
    resizeObserver.observe(wrapRef.value)
  }
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
})

const compactActions = computed(() => props.xingchi && wrapWidth.value > 0 && wrapWidth.value < 1050)

const fixedColumnWidth = computed(() => {
  if (props.xingchi) {
    return 48 + 72 + 72 + 96 + 84 + 140 + (props.showReward ? 88 : 0) + 76 + 84
      + (compactActions.value ? 48 : 108)
  }
  return 48 + 72 + 150 + 96 + 112 + 100 + 120 + 140
    + (props.showToken ? 84 : 0)
    + (props.rows?.some((row) => Boolean(row.deviceId)) ? 130 : 0)
})

const tableMinWidth = computed(() => fixedColumnWidth.value + 100)

const accountWidth = computed(() => {
  const max = props.xingchi ? 300 : 260
  if (!wrapWidth.value) return props.xingchi ? 140 : 220
  // 8px 余量：表格滚动条/边框不把最后一列挤出容器。
  const available = wrapWidth.value - fixedColumnWidth.value - 8
  return Math.min(max, Math.max(100, available))
})

const columns = computed<TableColumn[]>(() => {
  const list: TableColumn[] = [
    {
      key: 'name',
      title: t('page.accounts.colAccount'),
      mobile: 'title',
      width: accountWidth.value,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.name),
      hideable: false,
      render: renderAccount,
    },
    {
      key: 'status',
      title: t('page.accounts.colStatus'),
      mobile: 'subtitle',
      width: props.xingchi ? 72 : 96,
      render: renderStatus,
    },
  ]
  if (props.xingchi) {
    list.push({
      key: 'inflight',
      title: t('page.accounts.colInflight'),
      mobile: 'meta',
      width: 72,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.inflight),
      render: renderInflight,
    })
  }
  list.push({
    key: 'balance',
    title: t('page.accounts.colBalance'),
    mobile: 'meta',
    width: props.xingchi ? 96 : 150,
    numeric: true,
    sortable: true,
    sortOrder: sortOrderOf(SORT_STATE_KEY.balance),
    render: renderBalance,
  })
  list.push({
    key: 'today',
    title: t('page.accounts.colToday'),
    mobile: 'meta',
    width: props.xingchi ? 84 : 96,
    numeric: true,
    sortable: true,
    sortOrder: sortOrderOf(SORT_STATE_KEY.today),
    render: renderToday,
  })
  if (!props.xingchi) {
    list.push({
      key: 'expire',
      title: t('page.accounts.colExpire'),
      mobile: 'meta',
      width: 112,
      render: renderExpire,
    })
  } else {
    list.push({
      key: 'quota',
      title: t('page.accounts.colQuota'),
      mobile: 'meta',
      width: 140,
      render: renderQuota,
    })
  }
  if (props.showReward) {
    list.push({
      key: 'reward',
      title: t('page.accounts.colReward'),
      mobile: 'meta',
      width: props.xingchi ? 88 : 220,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.reward),
      render: renderReward,
    })
  }
  if (props.showToken) {
    list.push({
      key: 'token',
      title: t('page.accounts.colToken'),
      mobile: 'meta',
      width: 84,
      render: renderToken,
    })
  }
  // 设备号：wps-lingxi（MAC 台账）、marvis / workbuddy（qimei36）都有。
  // 一号一台、绑死不换，出问题才自动换 —— 这里显示的就是「它现在顶的那台」。
  // 其余按账号鉴权的平台没有设备概念，整屏都没有时会自动隐藏这一列。
  if (props.rows?.some((row) => Boolean(row.deviceId))) {
    list.push({
      key: 'device',
      title: t('page.accounts.colDevice'),
      mobile: 'meta',
      width: 130,
      render: renderDevice,
    })
  }
  list.push(
    {
      key: 'lastUsed',
      title: t('page.accounts.colLastUsed'),
      mobile: 'meta',
      width: props.xingchi ? 76 : 100,
      sortable: true,
      sortOrder: sortOrderOf(SORT_STATE_KEY.lastUsed),
      render: renderLastUsed,
    },
    {
      key: 'note',
      title: t('page.accounts.colNote'),
      mobile: 'hidden',
      width: props.xingchi ? 84 : 120,
      render: renderNote,
    },
    {
      key: 'actions',
      title: t('page.accounts.colActions'),
      mobile: 'actions',
      width: props.xingchi ? (compactActions.value ? 48 : 108) : 140,
      hideable: false,
      fixed: 'right',
      render: renderActions,
    },
  )
  return list
})

/* ------------------------------ 选择 / 批量 ------------------------------ */

const tableRef = ref<InstanceType<typeof DataTable> | null>(null)
const checkedKeys = ref<string[]>([])

function onCheckedKeys(keys: Array<string | number>): void {
  checkedKeys.value = keys.map(String)
}

const selectedIds = computed(() => {
  const keys = new Set(checkedKeys.value)
  return props.rows.filter((row) => keys.has(row.key)).map((row) => row.id)
})

/** 选中项可能跨页：用 key 直接还原 id（key 即 String(id)）。 */
function selectedAllIds(): number[] {
  const ids = checkedKeys.value.map((key) => Number(key)).filter((id) => Number.isFinite(id) && id > 0)
  return ids.length ? ids : selectedIds.value
}

function clearSelection(): void {
  checkedKeys.value = []
  tableRef.value?.clearSelection()
}

function bulk(action: BulkAction): void {
  const ids = selectedAllIds()
  if (!ids.length) return
  emit('bulk', action, ids.sort((a, b) => a - b))
}

function exportSelected(): void {
  const ids = selectedAllIds()
  if (!ids.length) return
  emit('exportSelected', ids.sort((a, b) => b - a))
}

defineExpose({ clearSelection })
</script>

<template>
  <div ref="wrapRef" class="acc-table-wrap" :class="{ 'acc-table-wrap--scroll': props.xingchi }">
  <span ref="balanceMeasureRef" class="acc-bal-measure" aria-hidden="true">{{ maxBalanceText }}</span>
  <div class="acc-table-inner" :style="props.xingchi ? { minWidth: tableMinWidth + 'px' } : undefined">
  <DataTable
    ref="tableRef"
    class="acc-table"
    table-id="accounts"
    :columns="columns"
    :data="rows"
    row-key="key"
    remote
    selectable
    :loading="loading"
    :refreshing="refreshing"
    :page="page"
    :page-size="pageSize"
    :item-count="total"
    :page-sizes="[50, 100, 200]"
    :empty-description="t('page.accounts.tableEmpty')"
    @update:page="(value: number) => emit('update:page', value)"
    @update:page-size="(value: number) => emit('update:pageSize', value)"
    @update:sorter="(sorter: SorterPayload | null) => emit('sorter', sorter)"
    @update:checked-keys="onCheckedKeys"
  >
    <template #toolbar>
      <slot name="toolbar" />
    </template>

    <template #bulk>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('enable')">
        {{ t('page.accounts.bulkEnable') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('disable')">
        {{ t('page.accounts.bulkDisable') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('refresh')">
        {{ t('page.accounts.bulkRefresh') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="bulk('check')">
        {{ t('page.accounts.bulkCheck') }}
      </Btn>
      <Btn variant="quiet" size="sm" :disabled="bulkBusy" @click="exportSelected">
        {{ t('page.accounts.exportSelection') }}
      </Btn>
      <Btn variant="danger" size="sm" :disabled="bulkBusy" @click="bulk('delete')">
        {{ t('common.delete') }}
      </Btn>
    </template>

    <template #empty>
      <Empty
        :illustration="hasFilters ? 'search' : 'empty'"
        :icon="Inbox"
        :description="hasFilters ? t('page.accounts.emptyFiltered') : t('page.accounts.emptyPlatform')"
      >
        <Btn v-if="hasFilters" variant="default" size="sm" @click="emit('resetFilters')">
          {{ t('page.accounts.clearFilters') }}
        </Btn>
        <template v-else>
          <Btn variant="default" size="sm" @click="emit('add')">
            {{ t('page.accounts.importAccounts') }}
          </Btn>
          <Btn variant="quiet" size="sm" @click="emit('reload')">{{ t('common.refresh') }}</Btn>
        </template>
      </Empty>
    </template>
  </DataTable>
  </div>
  </div>
</template>

<style scoped>
.acc-table-wrap {
  min-width: 0;
  width: 100%;
}

/* 只有星驰表在窄屏用外层横滚；其它平台保持 NDataTable 自身的滚动/吸附。 */
.acc-table-wrap--scroll {
  overflow-x: auto;
}

.acc-table-inner {
  width: 100%;
}

/* 实测当前页最长数字的真实渲染宽度，作为余额条比例尺。 */
.acc-bal-measure {
  position: absolute;
  visibility: hidden;
  pointer-events: none;
  white-space: nowrap;
  font-size: var(--fs-small);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.acc-table :deep(.acc-cell) {
  display: grid;
  gap: 1px;
  min-width: 0;
}

.acc-table :deep(.acc-cell__name) {
  display: block;
  flex: 1 1 auto;
  min-width: 0;
  max-width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  font: inherit;
  text-align: left;
  cursor: pointer;
  font-weight: 500;
  color: var(--fg);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.acc-table :deep(.acc-cell.is-disabled .acc-cell__name),
.acc-table :deep(.acc-cell.is-disabled .acc-cell__uid) {
  color: var(--fg-muted);
}

/*
 * 已禁用 = 整行灰（11 / 第 3 轮任务）：F1 的 DataTable 还没有 rowClass prop，
 * 先用 :has() 从账号格的 is-disabled 反推整行（Chrome 105+ / Safari 15.4+ / Firefox 121+；
 * 不支持的浏览器退化为只有账号格和余额灰，与上一轮一致）。F1 加 rowClass 后改成行类即可。
 * 操作列保持原色，禁用账号仍要能一眼找到「启用」。
 */
.acc-table :deep(tr:has(.acc-cell.is-disabled) > td:not(:last-child)),
.acc-table :deep(.mh-cards__item:has(.acc-cell.is-disabled)) {
  color: var(--fg-muted);
}

.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-strong),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-expire),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-note),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-cell__uid) {
  color: var(--fg-muted);
}

.acc-table :deep(tr:has(.acc-cell.is-disabled) .mh-meter),
.acc-table :deep(tr:has(.acc-cell.is-disabled) .acc-status) {
  filter: grayscale(1);
  opacity: 0.6;
}

.acc-table :deep(.acc-cell__name:hover) {
  color: var(--brand);
}

.acc-table :deep(.acc-cell__name:focus-visible) {
  outline: none;
  border-radius: var(--r-chip);
  box-shadow: 0 0 0 3px var(--ring);
}

/* 副行一行到底：UID 等宽、域名 sans 灰字，超长省略（不折行） */
.acc-table :deep(.acc-cell__sub) {
  display: flex;
  align-items: baseline;
  gap: var(--sp-1);
  min-width: 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-muted);
  white-space: nowrap;
  overflow: hidden;
}

.acc-table :deep(.acc-cell__uid) {
  flex: none;
  color: var(--fg-2);
}

.acc-table :deep(.acc-cell__sep) {
  flex: none;
  color: var(--fg-faint);
}

.acc-table :deep(.acc-cell__domain) {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.acc-table :deep(.acc-cell__id) {
  flex: none;
  font-size: var(--fs-small);
  color: var(--fg-muted);
}

.acc-table :deep(.acc-quota) {
  display: grid;
  gap: 2px;
  min-width: 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
}

.acc-table :deep(.acc-quota__line) {
  display: flex;
  align-items: baseline;
  gap: 4px;
  min-width: 0;
  white-space: nowrap;
}

.acc-table :deep(.acc-quota__label) {
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  text-overflow: ellipsis;
}

.acc-table :deep(.acc-quota__gap) {
  color: var(--fg-muted);
  font-variant-numeric: tabular-nums;
}

.acc-table :deep(.acc-quota__gap.is-warn) {
  color: var(--warn);
}

.acc-table :deep(.acc-status) {
  display: inline-flex;
  white-space: nowrap;
}

.acc-table :deep(.acc-balance) {
  display: grid;
  gap: 4px;
  min-width: 0;
}

.acc-table :deep(.acc-balance__text) {
  font-size: var(--fs-small);
  line-height: var(--lh-small);
}

.acc-table :deep(.acc-balance__total) {
  color: var(--fg-muted);
}

.acc-table :deep(.acc-strong) {
  font-weight: 500;
  color: var(--fg);
}

.acc-table :deep(.acc-muted-num) {
  color: var(--fg-muted);
}

.acc-table :deep(.acc-faint) {
  color: var(--fg-faint);
}

.acc-table :deep(.acc-muted) {
  color: var(--fg-muted);
  font-size: var(--fs-small);
  white-space: nowrap;
}

.acc-table :deep(.acc-note) {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: middle;
  font-size: var(--fs-small);
  color: var(--fg-2);
}

.acc-table :deep(.acc-expire) {
  font-size: var(--fs-small);
  color: var(--fg-2);
  white-space: nowrap;
}

.acc-table :deep(.acc-expire.is-warn) {
  color: var(--warn);
}

.acc-table :deep(.acc-expire.is-danger) {
  color: var(--danger);
}

.acc-table :deep(.acc-expire.is-neutral) {
  color: var(--fg-2);
}
/* 今日奖励：一行胶囊 + 一行「奖励日志」入口，纵向两行，不撑高行高。 */
.acc-table :deep(.acc-reward) {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.acc-table :deep(.acc-reward__chips) {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  min-width: 0;
}

.acc-table :deep(.acc-reward__chip) {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 6px;
  border-radius: var(--r-chip);
  background: var(--surface-2);
  font-size: var(--fs-small);
  line-height: 1;
  color: var(--fg-2);
  white-space: nowrap;
}

.acc-table :deep(.acc-reward__chip.is-ok) {
  background: var(--ok-soft);
  color: var(--ok);
}

.acc-table :deep(.acc-reward__chip.is-none) {
  color: var(--fg-muted);
}

.acc-table :deep(.acc-reward__chip.is-failed) {
  background: var(--danger-soft);
  color: var(--danger);
}

.acc-table :deep(.acc-reward__chip.is-unknown),
.acc-table :deep(.acc-reward__chip--plain) {
  background: transparent;
  padding: 0;
  color: var(--fg-muted);
}

.acc-table :deep(.acc-reward__log) {
  justify-self: start;
  padding: 0;
  border: 0;
  background: transparent;
  font: inherit;
  font-size: var(--fs-small);
  color: var(--fg-muted);
  cursor: pointer;
}

.acc-table :deep(.acc-reward__log:hover) {
  color: var(--brand);
}

.acc-table :deep(.acc-reward__log:focus-visible) {
  outline: none;
  border-radius: var(--r-chip);
  box-shadow: 0 0 0 3px var(--ring);
}

.acc-table :deep(.acc-reward__chip.is-stale) { color: var(--warn); }
.acc-table :deep(.acc-cell__main) {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

.acc-table :deep(.acc-inflight-slot) {
  flex: none;
  margin-left: auto;
  display: inline-flex;
}

.acc-table :deep(.acc-inflight) {
  flex: none;
  padding: 0 7px;
  border: 1px solid var(--border);
  border-radius: var(--r-chip);
  background: var(--surface-2);
  color: var(--fg-muted);
  font-size: var(--fs-small);
  line-height: 18px;
  font-variant-numeric: tabular-nums;
}

.acc-table :deep(.acc-inflight.is-hot) {
  color: var(--warn);
  border-color: color-mix(in srgb, var(--warn) 42%, var(--border));
  background: var(--warn-soft);
}

.acc-table :deep(.acc-inflight.is-live) {
  color: var(--brand);
  border-color: color-mix(in srgb, var(--brand) 35%, var(--border));
  background: color-mix(in srgb, var(--brand) 8%, var(--surface-2));
}


</style>
