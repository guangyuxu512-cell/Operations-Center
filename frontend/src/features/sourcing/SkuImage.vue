<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { NImage } from 'naive-ui'
import { imageRequestProps } from '@/shared/components/product-image'
import { sourcingApi } from './api'

const props = defineProps<{ candidateId: string; url: string | null; position: number | null; alt?: string }>()
const root = ref<HTMLElement | null>(null), localUrl = ref<string | null>(null)
let observer: IntersectionObserver | null = null, generation = 0
function clear() { generation++; if (localUrl.value) URL.revokeObjectURL(localUrl.value); localUrl.value = null }
async function load() {
  if (props.url || props.position == null || localUrl.value) return
  const current = ++generation
  try {
    const blob = await sourcingApi.skuImage(props.candidateId, props.position)
    if (current === generation) localUrl.value = URL.createObjectURL(blob)
  } catch { /* Keep the empty preview when the image cannot be read. */ }
}
onMounted(() => {
  if (typeof IntersectionObserver !== 'undefined' && root.value) {
    observer = new IntersectionObserver(entries => { if (entries.some(entry => entry.isIntersecting)) void load() })
    observer.observe(root.value)
  } else void load()
})
watch(() => [props.candidateId, props.url, props.position], () => { clear(); void load() })
onBeforeUnmount(() => { observer?.disconnect(); clear() })
</script>

<template>
  <span ref="root" class="sku-image">
    <NImage v-if="url || localUrl" :src="url || localUrl || ''" :alt="alt || 'SKU 图片'" :width="44" :height="44" :img-props="imageRequestProps" :previewed-img-props="imageRequestProps" object-fit="cover" />
    <span v-else>—</span>
  </span>
</template>

<style scoped>
.sku-image { display: grid; width: 44px; height: 44px; flex: 0 0 44px; place-items: center; background: var(--bg-subtle); color: var(--text-secondary); }
</style>
