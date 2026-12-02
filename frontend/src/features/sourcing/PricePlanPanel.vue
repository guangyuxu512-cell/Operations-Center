<script setup lang="ts">
import { computed, h, nextTick, ref, watch } from 'vue'
import { NAlert, NButton, NCard, NFormItem, NGi, NGrid, NInput, NInputNumber, NSpace, NTag, NTooltip, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'
import DataTable from '@/shared/components/DataTable.vue'
import { sourcingApi, type PricingPlan } from './api'
import SkuCode from './SkuCode.vue'

type Stage = { id: string; name: string; gift: number | null }
const props = defineProps<{ candidateId: string; skuId: string; skuName: string; merchantCode: string | null;
  writable: boolean; supplierCost: string | null; currentListingPrice?: string | null }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const message = useMessage()
const plan = ref<PricingPlan | null>(null), loading = ref(false), saving = ref(false), error = ref('')
const planCard = ref<InstanceType<typeof NCard> | null>(null)
const normal = ref<number | null>(null), discount = ref<number | null>(null), stages = ref<Stage[]>([])
let loadGeneration = 0
const listing = computed(() => normal.value != null && discount.value != null && discount.value > 0
  ? Math.round((Math.round(normal.value * 100) * 1000) / Math.round(discount.value * 100)) / 100 : null)
const currentListing = computed(() => {
  if (!props.currentListingPrice || !/^\d+(?:\.\d{1,2})?$/.test(props.currentListingPrice)) return null
  const value = Number(props.currentListingPrice)
  return Number.isFinite(value) ? value : null
})
function amount(value: number | null) { return value == null || !Number.isFinite(value) ? '—' : `¥${value.toFixed(2)}` }
function stageResult(stage: Stage) {
  if (normal.value == null || stage.gift == null || stage.gift > normal.value) return { buyer: null, gross: null, rate: null }
  const buyerCents = Math.round(normal.value * 100) - Math.round(stage.gift * 100)
  const costCents = props.supplierCost == null ? null : Math.round(Number(props.supplierCost) * 100)
  const grossCents = costCents == null ? null : buyerCents - costCents
  return { buyer: buyerCents / 100, gross: grossCents == null ? null : grossCents / 100,
    rate: grossCents == null || buyerCents <= 0 ? null : grossCents * 100 / buyerCents }
}
const columns = computed<DataTableColumns<Stage>>(() => [
  { title: '阶段', key: 'name', width: 180, render: row => h(NInput, { value: row.name, maxlength: 80,
    disabled: !props.writable, 'onUpdate:value': (value: string) => { row.name = value } }) },
  { title: '新人礼金', key: 'gift', width: 150, render: row => h(NInputNumber, { value: row.gift,
    min: 0, max: 9999999999.99, precision: 2, disabled: !props.writable,
    'onUpdate:value': (value: number | null) => { row.gift = value } }) },
  { title: '新人到手价', key: 'buyer', minWidth: 120, render: row => amount(stageResult(row).buyer) },
  { title: () => h(NTooltip, {}, { trigger: () => h('span', '参考毛利'),
    default: () => '按货源价和运费计算，未包含平台费用等其他成本' }),
    key: 'gross', minWidth: 110, render: row => amount(stageResult(row).gross) },
  { title: '毛利率', key: 'rate', minWidth: 100, render: row => {
    const rate = stageResult(row).rate
    return rate == null ? '—' : `${rate.toFixed(2)}%`
  } },
  { title: '操作', key: 'action', width: 76, render: row => props.writable
    ? h(NButton, { text: true, type: 'error', onClick: () => { stages.value = stages.value.filter(item => item.id !== row.id) } }, { default: () => '删除' }) : null },
])
async function load() {
  const generation = ++loadGeneration
  loading.value = true; error.value = ''; plan.value = null; normal.value = null; discount.value = null; stages.value = []
  try {
    const result = await sourcingApi.pricing(props.candidateId, props.skuId)
    if (generation !== loadGeneration) return
    plan.value = result
    normal.value = result.normalPrice == null ? null : Number(result.normalPrice)
    discount.value = result.discountZhe == null ? null : Number(result.discountZhe)
    stages.value = (result.stages ?? []).map(item => ({ id: item.id, name: item.name, gift: Number(item.gift) }))
  } catch (failure) {
    if (generation === loadGeneration) error.value = failure instanceof Error ? failure.message : '读取失败'
  } finally { if (generation === loadGeneration) loading.value = false }
}
watch(() => [props.candidateId, props.skuId], () => { void load() }, { immediate: true })
async function addStage() {
  if (stages.value.length >= 50) return
  stages.value.push({ id: crypto.randomUUID(), name: '', gift: null })
  await nextTick()
  const card = planCard.value?.$el as HTMLElement | undefined
  const body = card?.querySelector<HTMLElement>('.n-data-table-base-table-body .n-scrollbar-container')
  const rows = body?.querySelectorAll<HTMLElement>('.n-data-table-tbody .n-data-table-tr')
  const row = rows?.item(rows.length - 1)
  if (!body || !row) return
  body.scrollTop = body.scrollHeight
  const outer = card?.closest<HTMLElement>('.n-scrollbar-container')
  if (outer) {
    const offset = row.getBoundingClientRect().bottom - outer.getBoundingClientRect().bottom
    if (offset > 0) outer.scrollTop += offset + 8
  }
  row.querySelector<HTMLInputElement>('input')?.focus({ preventScroll: true })
}
async function save() {
  if (!plan.value || normal.value == null || normal.value <= 0 || discount.value == null || discount.value <= 0 || discount.value > 10) {
    message.error('请填写常规售价和折扣'); return
  }
  if (stages.value.some(item => !item.name.trim() || item.gift == null || item.gift < 0 || item.gift > normal.value!)) {
    message.error('请填写阶段名称和有效的新人礼金'); return
  }
  saving.value = true
  const generation = loadGeneration
  try {
    const result = await sourcingApi.savePricing(props.candidateId, props.skuId, {
      captureVersion: plan.value.captureVersion, expectedVersion: plan.value.version,
      normalPrice: normal.value.toFixed(2), discountZhe: discount.value.toFixed(2),
      stages: stages.value.map(item => ({ id: item.id, name: item.name.trim(), gift: item.gift!.toFixed(2) })),
    })
    if (generation === loadGeneration) { plan.value = result; emit('saved'); message.success('已保存') }
  } catch (failure) { if (generation === loadGeneration) message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { saving.value = false }
}
</script>

<template>
  <NCard ref="planCard" class="pricing-plan" size="small" :bordered="true">
    <template #header><NSpace align="center"><strong>{{ skuName }} · 阶梯定价</strong><SkuCode :code="merchantCode" /></NSpace></template>
    <template #header-extra>
      <NSpace align="center" size="small">
        <NButton v-if="writable && !error && plan?.status !== 'stale'" size="small" :disabled="stages.length >= 50 || loading || !plan" @click="addStage">添加阶段</NButton>
        <NButton v-if="writable && !error && plan?.status !== 'stale'" type="primary" size="small" :loading="saving" :disabled="loading || !plan" @click="save">保存方案</NButton>
        <NButton text @click="emit('close')">收起</NButton>
      </NSpace>
    </template>
    <NAlert v-if="error" type="error">{{ error }} <NButton text type="primary" @click="load">重试</NButton></NAlert>
    <NAlert v-else-if="plan?.status === 'stale'" type="warning">采集资料已变化，请重新核对。</NAlert>
    <template v-else>
      <NGrid class="pricing-fields" cols="1 s:3" responsive="screen" :x-gap="16">
        <NGi><NFormItem label="常规售价"><NInputNumber v-model:value="normal" :min="0.01" :max="9999999999.99" :precision="2" :disabled="!writable || loading" /></NFormItem></NGi>
        <NGi><NFormItem label="折扣（折）"><NInputNumber v-model:value="discount" :min="0.01" :max="10" :precision="2" :disabled="!writable || loading" /></NFormItem></NGi>
        <NGi><NFormItem :label="listing == null && currentListing != null ? '当前上货价' : '上货价'"><NTag :bordered="false">{{ amount(listing ?? currentListing) }}</NTag></NFormItem></NGi>
      </NGrid>
      <DataTable :columns="columns" :data="stages" :row-key="row => (row as Stage).id" :scroll-x="736" viewport="fill" show-header-when-empty empty-description="暂无定价阶段" />
    </template>
  </NCard>
</template>

<style scoped>
.pricing-plan { display: flex; height: 100%; min-height: 320px; flex-direction: column; }
.pricing-plan :deep(.n-card-content) { display: flex; min-height: 0; flex: 1; flex-direction: column; }
.pricing-plan :deep(.n-card-header) { position: sticky; top: 0; z-index: 2; background: var(--bg-surface); }
.pricing-fields { flex-shrink: 0; }
</style>
