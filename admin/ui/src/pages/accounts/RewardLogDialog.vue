<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { NModal } from 'naive-ui'
import { Gift } from 'lucide-vue-next'
import { Btn, Empty, ErrorBlock } from '@/components'
import { useKeepAliveSuspended } from '@/composables'
import { isAbortError } from '@/api/http'
import { failureText } from '@/utils/error'
import { useI18n } from '@/i18n'
import { getRewardEvents, normalizeRewardItems, toRewardEventViews, type XingchiRewardEvent } from '@/api/xingchi'

const props = withDefaults(defineProps<{ show: boolean; accountId: number | null; accountName?: string; limit?: number }>(),
  { accountName: '', limit: 50 })
const emit = defineEmits<{ (event: 'update:show', value: boolean): void }>()
const { t } = useI18n()
const suspended = useKeepAliveSuspended()
const eventLimit = computed(() => Math.min(500, Math.max(1, Math.trunc(Number(props.limit) || 50))))
const loading = ref(false)
const error = ref('')
const items = ref<XingchiRewardEvent[]>([])
const rows = computed(() => toRewardEventViews(items.value, t))
const loaded = ref(false)
let controller: AbortController | null = null

function cancel(): void {
  controller?.abort()
  controller = null
  loading.value = false
}
async function load(): Promise<void> {
  cancel()
  const accountId = props.accountId
  if (!props.show || suspended.value || !Number.isSafeInteger(accountId) || !accountId || accountId < 1) return
  const current = new AbortController()
  controller = current
  loading.value = true
  error.value = ''
  try {
    const payload = await getRewardEvents(accountId, eventLimit.value, current.signal)
    if (controller !== current || !props.show || suspended.value || props.accountId !== accountId) return
    items.value = normalizeRewardItems<XingchiRewardEvent>(payload).filter((item) => item?.account_id === accountId)
    loaded.value = true
  } catch (err) {
    if (controller !== current || isAbortError(err)) return
    error.value = failureText(t('page.accounts.rewardLogFailed'), err)
    items.value = []
  } finally {
    if (controller === current) { controller = null; loading.value = false }
  }
}
function close(): void { emit('update:show', false) }
watch(() => [props.show && !suspended.value, props.accountId, eventLimit.value] as const, ([show, id]) => {
  cancel()
  items.value = []
  loaded.value = false
  error.value = ''
  if (show && id) void load()
}, { immediate: true, flush: 'sync' })
onBeforeUnmount(cancel)
</script>

<template>
  <n-modal
    :show="show && !suspended"
    preset="card"
    class="acc-reward-log"
    :title="t('page.accounts.rewardLogTitle', { name: accountName || '' })"
    :bordered="false"
    :style="{ width: 'min(680px, calc(100vw - 32px))' }"
    @update:show="(value: boolean) => emit('update:show', value)"
  >
    <p class="acc-reward-log__intro">{{ t('page.accounts.rewardLogIntro', { limit: eventLimit }) }}</p>

    <div v-if="loading" class="acc-reward-log__skeleton" aria-busy="true">
      <div v-for="index in 4" :key="index" class="acc-reward-log__skeleton-row mh-skeleton" />
    </div>
    <ErrorBlock
      v-else-if="error"
      :title="error"
      compact
      :retry-label="t('page.accounts.rewardLogRetry')"
      @retry="load"
    />
    <Empty
      v-else-if="loaded && !rows.length"
      compact
      :icon="Gift"
      :description="t('page.accounts.rewardLogEmpty')"
    />
    <ul v-else-if="rows.length" class="acc-reward-log__list">
      <li v-for="row in rows" :key="row.key" class="acc-reward-log__row">
        <span class="acc-reward-log__action">{{ row.actionLabel }}</span>
        <span :class="['acc-reward-log__status', `is-${row.statusTone}`]">{{ row.statusLabel }}</span>
        <span class="acc-reward-log__amount tnum">{{ row.amountText || '—' }}</span>
        <span class="acc-reward-log__day mono">{{ row.day || '—' }}</span>
        <span class="acc-reward-log__time" :title="row.timeTitle">{{ row.timeText }}</span>
      </li>
    </ul>

    <template #footer>
      <div class="acc-reward-log__footer">
        <Btn variant="quiet" size="sm" :loading="loading" @click="load">
          {{ t('page.accounts.rewardLogRefresh') }}
        </Btn>
        <Btn variant="default" size="sm" @click="close">{{ t('common.close') }}</Btn>
      </div>
    </template>
  </n-modal>
</template>

<style scoped>
.acc-reward-log__intro {
  margin: 0 0 var(--sp-3);
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-muted);
  text-wrap: pretty;
}

.acc-reward-log__skeleton {
  display: grid;
  gap: var(--sp-2);
}

.acc-reward-log__skeleton-row {
  height: 14px;
  border-radius: var(--r-chip);
}

.acc-reward-log__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  max-height: 52vh;
  overflow: auto;
}

.acc-reward-log__row {
  display: grid;
  grid-template-columns: 72px 88px minmax(0, 1fr) 96px 108px;
  gap: var(--sp-2);
  align-items: center;
  min-height: var(--row-h-compact, 36px);
  border-bottom: 1px solid var(--border-soft);
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-2);
}

.acc-reward-log__row:last-child {
  border-bottom: 0;
}

.acc-reward-log__action {
  color: var(--fg);
  font-weight: 500;
}

.acc-reward-log__status.is-ok {
  color: var(--ok, var(--brand));
}

.acc-reward-log__status.is-warn {
  color: var(--warn);
}

.acc-reward-log__status.is-danger {
  color: var(--danger);
}

.acc-reward-log__status.is-neutral {
  color: var(--fg-muted);
}

.acc-reward-log__amount {
  text-align: right;
}

.acc-reward-log__day {
  color: var(--fg-muted);
}

.acc-reward-log__time {
  text-align: right;
  color: var(--fg-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.acc-reward-log__footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--sp-2);
  width: 100%;
}

@media (max-width: 767px) {
  .acc-reward-log__row {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) max-content;
  }

  .acc-reward-log__time {
    grid-column: 1 / -1;
    text-align: left;
  }

  .acc-reward-log__day {
    display: none;
  }
}
</style>
