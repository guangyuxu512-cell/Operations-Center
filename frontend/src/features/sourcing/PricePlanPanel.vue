<script setup lang="ts">
import { computed, h, ref, watch } from 'vue'
import { NAlert, NButton, NCard, NFormItem, NGi, NGrid, NInput, NInputNumber, NSelect, NSpace, NText, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'

import DataTable from '@/shared/components/DataTable.vue'
import { sourcingApi, type ProductPricingPlan, type ProductPricingSku } from './api'
import SkuCode from './SkuCode.vue'

type Stage = { id: string; name: string; gift: number | null }
const props = defineProps<{ candidateId: string; writable: boolean }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const message = useMessage()
const plan = ref<ProductPricingPlan | null>(null)
const discount = ref<number | null>(10), stages = ref<Stage[]>([]), stageId = ref<string | null>(null)
const normalEdits = ref(new Map<string, number | null>())
const loading = ref(false), saving = ref(false), error = ref('')
let generation = 0

const canEdit = computed(() => props.writable && !!plan.value && !plan.value.transferPending)
const disabled = computed(() => !canEdit.value || loading.value || saving.value)
const activeStage = computed(() => stages.value.find(stage => stage.id === stageId.value))
const stageOptions = computed(() => stages.value.map(stage => ({
  value: stage.id,
  label: stage.name + ' · ' + amount(stage.gift),
})))

function cents(value: string | number | null) { return value == null ? null : Math.round(Number(value) * 100) }
function amount(value: number | null) { return value == null ? '—' : `${value < 0 ? '-' : ''}¥${Math.abs(value).toFixed(2)}` }
function normalCents(row: ProductPricingSku) {
  if (normalEdits.value.has(row.skuId)) return cents(normalEdits.value.get(row.skuId) ?? null)
  const listing = cents(row.listingPrice)
  if (row.priceBasis === 'listing' && listing != null && discount.value != null) {
    return Math.round(listing * Math.round(discount.value * 100) / 1000)
  }
  return cents(row.normalPrice)
}
function listingCents(row: ProductPricingSku) {
  if (row.priceBasis === 'listing' && !normalEdits.value.has(row.skuId)) return cents(row.listingPrice)
  const normal = normalCents(row), rate = cents(discount.value)
  return normal != null && rate && rate > 0 ? Math.round(normal * 1000 / rate) : null
}
function stageProfit(row: ProductPricingSku) {
  const normal = normalCents(row), gift = activeStage.value ? cents(activeStage.value.gift) : 0
  if (normal == null || gift == null || gift > normal) return { buyer: null, gross: null, rate: null }
  const buyer = normal - gift, cost = cents(row.supplierCost)
  const gross = cost == null ? null : buyer - cost
  return { buyer, gross, rate: gross == null || buyer <= 0 ? null : gross * 100 / buyer }
}
const money = (value: number | null) => amount(value == null ? null : value / 100)
const losses = computed(() => (plan.value?.skus ?? []).filter(row => (stageProfit(row).gross ?? 0) < 0).length)
const columns: DataTableColumns<ProductPricingSku> = [
  { title: '商品 SKU', key: 'skuId', width: 190, render: row =>
    h(NSpace, { vertical: true, size: 2 }, { default: () => [row.name, h(SkuCode, { code: row.merchantCode })] }) },
  { title: '成本（含运费）', key: 'supplierCost', width: 114, align: 'right',
    render: row => row.supplierCost == null ? '待确认' : money(cents(row.supplierCost)) },
  { title: '常规售价', key: 'normalPrice', width: 118, align: 'right', render: row => {
    const normal = normalCents(row)
    if (!canEdit.value || plan.value?.transferred || !row.matched) return money(normal)
    return h(NInputNumber, { value: normal == null ? null : normal / 100, min: 0.01, max: 9999999999.99,
      precision: 2, showButton: false, size: 'small', disabled: disabled.value, placeholder: '待定价',
      inputProps: { 'aria-label': `${row.name}常规售价` },
      'onUpdate:value': (value: number | null) => { normalEdits.value.set(row.skuId, value) },
    })
  } },
  { title: '上货价', key: 'listingPrice', width: 100, align: 'right', render: row => money(listingCents(row)) },
  { title: '新人到手价', key: 'buyer', width: 104, align: 'right', render: row => money(stageProfit(row).buyer) },
  { title: '参考毛利', key: 'gross', width: 94, align: 'right', render: row => {
    const gross = stageProfit(row).gross
    return gross != null && gross < 0 ? h(NText, { type: 'error' }, { default: () => money(gross) }) : money(gross)
  } },
  { title: '毛利率', key: 'rate', width: 90, align: 'right', render: row => {
    const rate = stageProfit(row).rate
    if (rate == null) return '—'
    return rate < 0 ? h(NText, { type: 'error' }, { default: () => `${rate.toFixed(2)}%` }) : `${rate.toFixed(2)}%`
  } },
]

function apply(value: ProductPricingPlan, preferredStage?: string | null) {
  plan.value = value
  discount.value = value.discountZhe == null ? (value.status === 'needs_review' ? null : 10) : Number(value.discountZhe)
  stages.value = value.stages.map(stage => ({ ...stage, gift: Number(stage.gift) }))
  stageId.value = stages.value.find(stage => stage.id === preferredStage)?.id ?? stages.value[0]?.id ?? null
  normalEdits.value.clear()
}

async function load() {
  const request = ++generation
  loading.value = true
  error.value = ''
  plan.value = null
  try {
    const value = await sourcingApi.pricing(props.candidateId)
    if (request === generation) apply(value)
  } catch (failure) {
    if (request === generation) error.value = failure instanceof Error ? failure.message : '读取定价失败'
  } finally {
    if (request === generation) loading.value = false
  }
}
watch(() => props.candidateId, () => { void load() }, { immediate: true })

function addStage() {
  const id = crypto.randomUUID()
  stages.value.push({ id, name: `阶段 ${stages.value.length + 1}`, gift: 0 })
  stageId.value = id
}
function removeStage() {
  const index = stages.value.findIndex(stage => stage.id === stageId.value)
  if (index < 0) return
  stages.value.splice(index, 1)
  stageId.value = stages.value[Math.min(index, stages.value.length - 1)]?.id ?? null
}
async function save() {
  if (disabled.value || !plan.value) return
  const discountValue = discount.value
  if (discountValue == null || discountValue <= 0 || discountValue > 10) { message.error('请填写商品折扣'); return }
  if (stages.value.some(stage => !stage.name.trim() || stage.gift == null || stage.gift < 0)) {
    message.error('请填写阶段名称和新人礼金'); return
  }
  const skuPrices = []
  for (const [skuId, normal] of normalEdits.value) {
    if (normal == null || normal <= 0) { message.error('请填写修改行的常规售价'); return }
    skuPrices.push({ skuId, normalPrice: normal.toFixed(2) })
  }
  const request = generation
  saving.value = true
  try {
    const value = await sourcingApi.savePricing(props.candidateId, {
      captureVersion: plan.value.captureVersion, expectedVersion: plan.value.version,
      discountZhe: discountValue.toFixed(2),
      stages: stages.value.map(stage => ({ id: stage.id, name: stage.name.trim(), gift: stage.gift!.toFixed(2) })),
      skuPrices,
    })
    if (request === generation) { apply(value, stageId.value); emit('saved'); message.success('已保存') }
  } catch (failure) {
    if (request === generation) message.error(failure instanceof Error ? failure.message : '保存失败')
  } finally { saving.value = false }
}
</script>

<template>
  <NCard class="pricing-plan" size="small" :bordered="true" content-style="display:flex;flex-direction:column;min-height:0">
    <template #header>商品定价</template>
    <template #header-extra>
      <NSpace size="small">
        <NButton v-if="canEdit" type="primary" size="small" :loading="saving" :disabled="loading" @click="save">保存方案</NButton>
        <NButton text :disabled="saving" @click="emit('close')">返回货源匹配</NButton>
      </NSpace>
    </template>
    <NAlert v-if="error" type="error">{{ error }} <NButton text type="primary" @click="load">重试</NButton></NAlert>
    <div v-else-if="loading">加载定价中</div>
    <template v-else-if="plan">
      <NAlert v-if="plan.status === 'needs_review'" type="warning">旧 SKU 的优惠方案有差异，请设置商品统一优惠。</NAlert>
      <NAlert v-if="plan.transferPending" type="warning">转入商品库待确认，当前方案暂不可编辑。</NAlert>
      <NGrid cols="1 s:2 m:5" responsive="screen" :x-gap="12">
        <NGi><NFormItem label="统一折扣（折）"><NInputNumber v-model:value="discount" :min="0.01" :max="10" :precision="2"
          :disabled="disabled" :input-props="{ 'aria-label': '统一折扣' }" /></NFormItem></NGi>
        <NGi><NFormItem label="阶段新人券"><NSelect v-model:value="stageId" :options="stageOptions" placeholder="请选择阶段"
          :disabled="saving || !stages.length" aria-label="查看阶段" /></NFormItem></NGi>
        <NGi><NFormItem v-if="activeStage" label="阶段名称"><NInput v-model:value="activeStage.name" maxlength="80" :disabled="disabled" /></NFormItem></NGi>
        <NGi><NFormItem v-if="activeStage" label="新人礼金（元）"><NInputNumber v-model:value="activeStage.gift" :min="0"
          :max="9999999999.99" :precision="2" :disabled="disabled" :input-props="{ 'aria-label': '新人礼金' }" /></NFormItem></NGi>
        <NGi v-if="canEdit"><NFormItem label="阶段管理"><NSpace size="small">
          <NButton size="small" :disabled="disabled || stages.length >= 50" @click="addStage">添加阶段</NButton>
          <NButton v-if="activeStage" text type="error" :disabled="disabled" @click="removeStage">删除</NButton>
        </NSpace></NFormItem></NGi>
      </NGrid>
      <NSpace align="center" justify="space-between">
        <strong>SKU 利润</strong>
        <NText v-if="losses" type="error">{{ losses }} 个 SKU 毛利为负</NText>
      </NSpace>
      <DataTable class="profit-table" :columns="columns" :data="plan.skus" :row-key="row => (row as ProductPricingSku).skuId"
        :scroll-x="810" viewport="fill" show-header-when-empty empty-description="暂无 SKU" />
    </template>
  </NCard>
</template>

<style scoped>
.pricing-plan { min-height: 0; flex: 1; }
.profit-table { min-height: 0; flex: 1; margin-top: 8px; }
</style>
