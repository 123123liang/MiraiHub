<script setup lang="ts">
/**
 * 星驰余额：数字 + 长度比例条。
 *
 * 十条共享同一个比例尺（宽度 = 当前页最长数字的渲染宽度）；每条长度 =
 * 余额 / 当前页最大余额。不是亮度、不是 remain/total（星驰 remain 恒等于
 * total，按比例会永远满格）。未知余额只显示“—”，不画条。
 */
import { computed } from 'vue'
import TitleTip from '@/components/base/TitleTip.vue'

const props = withDefaults(defineProps<{
  text: string
  value: number
  max: number
  /** 比例尺字符宽度（当前页最长数字）；由表格按页计算。 */
  scaleCh: number
  /** 实测的最长数字渲染宽度（px）；有值时优先于 ch 估算。 */
  scalePx?: number
  title?: string
  unknown?: boolean
}>(), { title: '', unknown: false })

const ratio = computed(() => {
  if (!Number.isFinite(props.value) || !Number.isFinite(props.max) || props.max <= 0) return 0
  return Math.min(1, Math.max(0, props.value / props.max))
})
</script>

<template>
  <TitleTip :content="title">
    <span class="acc-bal-meter" :style="{ '--acc-bal-scale': (scalePx ?? 0) > 0 ? `${scalePx}px` : `${Math.max(1, scaleCh)}ch` }">
      <span class="acc-bal-meter__num tnum">{{ text }}</span>
      <span v-if="!unknown" class="acc-bal-meter__bar" aria-hidden="true">
        <i :style="{ width: ratio * 100 + '%' }" />
      </span>
    </span>
  </TitleTip>
</template>

<style scoped>
.acc-bal-meter {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 3px;
  width: var(--acc-bal-scale);
  max-width: 100%;
  margin-left: auto;
  min-width: 0;
}

.acc-bal-meter__num {
  display: block;
  max-width: 100%;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  font-weight: 600;
  color: var(--fg);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.acc-bal-meter__bar {
  position: relative;
  display: block;
  width: 100%;
  height: 2px;
  border-radius: 2px;
  background: color-mix(in srgb, var(--fg-muted) 20%, transparent);
  overflow: hidden;
}

.acc-bal-meter__bar i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: color-mix(in srgb, var(--brand) 70%, transparent);
}
</style>
