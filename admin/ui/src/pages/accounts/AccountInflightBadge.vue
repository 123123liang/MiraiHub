<script setup lang="ts">
import { computed, inject } from 'vue'
import TitleTip from '@/components/base/TitleTip.vue'
import { inflightCount } from '@/api/xingchi-inflight'
import { XINGCHI_INFLIGHT } from '@/composables/useXingchiInflight'
import { useI18n } from '@/i18n'

const props = defineProps<{ accountId: number; inflight: number | null; inflightLimit: number | null }>()
const live = inject(XINGCHI_INFLIGHT, null)
const { t } = useI18n()
// A stream update stays in this leaf; table rows/columns and other cells keep their references.
const count = computed(() => live?.value
  ? live.value.counts[String(props.accountId)] ?? 0 : inflightCount(props.inflight))
const countText = computed(() => count.value === null ? '—' : String(count.value))
const title = computed(() => t('page.accounts.inflightTitle', {
  n: countText.value,
  limit: inflightCount(props.inflightLimit) !== null && props.inflightLimit! > 0 ? String(props.inflightLimit) : '—',
}))
</script>

<template>
  <TitleTip :content="title">
    <span :class="['acc-inflight', count !== null && count > 0 ? 'is-live' : '']">{{ t('page.accounts.inflightBadge', { n: countText }) }}</span>
  </TitleTip>
</template>
