<script setup lang="ts">
import { computed } from 'vue'
import { NButton, NPopover, useMessage } from 'naive-ui'

const props = defineProps<{ code: string | null | undefined; compact?: boolean }>()
const message = useMessage()
const shortCode = computed(() => {
  const value = props.code
  return value && value.length > 18 ? `${value.slice(0, 8)}…${value.slice(-4)}` : value
})
async function copyCode() {
  if (!props.code) return
  try {
    await navigator.clipboard.writeText(props.code)
    message.success('已复制')
  } catch {
    message.error('无法复制，请手动选择编码')
  }
}
</script>

<template>
  <span class="sku-code">
    <span class="sku-code__label">{{ compact ? '编码：' : 'SKU 编码：' }}</span>
    <NPopover v-if="code" trigger="click" placement="bottom-start">
      <template #trigger>
        <NButton text type="primary" size="tiny" :title="code" :aria-label="`查看完整 SKU 编码 ${code}`">{{ shortCode }}</NButton>
      </template>
      <div class="sku-code__detail"><span>{{ code }}</span><NButton size="tiny" @click="copyCode">复制</NButton></div>
    </NPopover>
    <span v-else>—</span>
  </span>
</template>

<style scoped>
.sku-code { display: flex; min-width: 0; max-width: 100%; align-items: center; overflow: hidden; white-space: nowrap; }
.sku-code__label { flex-shrink: 0; color: var(--text-secondary); font-size: var(--font-size-secondary); }
.sku-code :deep(.n-button) { min-width: 0; max-width: 100%; flex: 0 1 auto; overflow: hidden; }
.sku-code :deep(.n-button__content) { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sku-code__detail { display: flex; max-width: min(420px, 75vw); align-items: flex-start; gap: var(--space-2); overflow-wrap: anywhere; }
</style>
