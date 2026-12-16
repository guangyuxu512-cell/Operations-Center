<script setup lang="ts">
import { computed, h, ref, watch } from 'vue'
import { NAlert, NButton, NCard, NEllipsis, NFormItem, NGi, NGrid, NInput, NInputNumber, NSpace, NText, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'

import DataTable from '@/shared/components/DataTable.vue'
import { sourcingApi, type PricingStage, type ProductPricingPlan, type ProductPricingSku } from './api'
import SkuCode from './SkuCode.vue'

type StageProfit = Pick<PricingStage, 'id' | 'name'> & {
  buyer: number | null
  gross: number | null
  rate: number | null
  estimated: boolean
}
type PricingRow = ProductPricingSku & { profits: StageProfit[] }
const props = defineProps<{ candidateId: string; writable: boolean }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const message = useMessage()
const plan = ref<ProductPricingPlan | null>(null)
const discount = ref<number | null>(10), stages = ref<PricingStage[]>([])
const normalEdits = ref(new Map<string, number | null>())
const loading = ref(false), saving = ref(false), error = ref('')
let generation = 0

const canEdit = computed(() => props.writable && !!plan.value && !plan.value.transferPending)
const disabled = computed(() => !canEdit.value || loading.value || saving.value)
function validGift(value: string) { return /^\d{1,10}$/.test(value) }
const invalidGift = computed(() => stages.value.some(stage => !validGift(stage.gift)))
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
function stageProfit(normal: number | null, cost: number | null, goodsCost: number | null, gift: number | null) {
  if (normal == null || gift == null || gift > normal) return { buyer: null, gross: null, rate: null, estimated: false }
  const buyer = normal - gift
  const estimated = cost == null && goodsCost != null
  const knownCost = cost ?? goodsCost
  const gross = knownCost == null ? null : Math.round(buyer * 92 / 100) - knownCost
  return { buyer, gross, rate: gross == null || buyer <= 0 ? null : gross * 100 / buyer, estimated }
}
const money = (value: number | null) => amount(value == null ? null : value / 100)
const pricingRows = computed<PricingRow[]>(() => {
  const visibleStages = stages.value.length ? stages.value : [{ id: 'regular', name: '无新人礼金', gift: '0' }]
  return (plan.value?.skus ?? []).map(row => {
    const normal = normalCents(row), cost = cents(row.supplierCost), goodsCost = cents(row.supplierGoodsCost ?? null)
    return { ...row, profits: visibleStages.map(stage => ({
      id: stage.id, name: stage.name || '未命名阶段',
      ...stageProfit(normal, cost, goodsCost, /^\d{1,10}(\.\d{1,2})?$/.test(stage.gift) ? cents(stage.gift) : null),
    })) }
  })
})
const losses = computed(() => pricingRows.value.filter(row => row.profits.some(p => (p.gross ?? 0) < 0)).length)

function profitLines(row: PricingRow, text: (profit: StageProfit) => string, isLoss?: (profit: StageProfit) => boolean) {
  return row.profits.map(profit => {
    const label = text(profit)
    return h('div', { key: profit.id, class: 'profit-line', title: label },
      isLoss?.(profit) ? h(NText, { type: 'error' }, { default: () => label }) : label)
  })
}

const columns: DataTableColumns<PricingRow> = [
  { title: '商品 SKU', key: 'skuId', width: 176, render: row =>
    h(NSpace, { vertical: true, size: 2 }, { default: () => [row.name, h(SkuCode, { code: row.merchantCode, compact: true })] }) },
  { title: '参考成本', key: 'supplierCost', width: 196, align: 'right', render: row => {
    if (row.supplierCost != null) return `${money(cents(row.supplierCost))}${row.shippingEstimated ? '（含预估退货运费）' : '（含运费）'}`
    return row.supplierGoodsCost == null ? '待确认' : `${money(cents(row.supplierGoodsCost))}（未计运费）`
  } },
  { title: '运费', key: 'shipping', width: 130, align: 'right', render: row => row.shipping == null
    ? '待确认' : `${money(cents(row.shipping))}${row.shippingEstimated ? '（预估）' : ''}` },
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
  { title: '阶段', key: 'stage', width: 128, render: row => profitLines(row, p => p.name) },
  { title: '新人到手价', key: 'buyer', width: 104, align: 'right', render: row => profitLines(row, p => money(p.buyer)) },
  { title: '参考毛利', key: 'gross', width: 160, align: 'right',
    render: row => profitLines(row, p => `${money(p.gross)}${p.estimated ? '（未计运费）' : ''}`, p => (p.gross ?? 0) < 0) },
  { title: '毛利率', key: 'rate', width: 154, align: 'right',
    render: row => profitLines(row, p => p.rate == null ? '—' : `${p.rate.toFixed(2)}%${p.estimated ? '（未计运费）' : ''}`, p => (p.rate ?? 0) < 0) },
]
const profitWidth = columns.reduce((width, column) => width + Number(column.width), 0)

function apply(value: ProductPricingPlan) {
  plan.value = value
  discount.value = value.discountZhe == null ? (value.status === 'needs_review' ? null : 10) : Number(value.discountZhe)
  // Display historic fractions verbatim. Never round them into a new discount on blur.
  stages.value = value.stages.map(stage => ({ ...stage, gift: String(stage.gift).replace(/\.0+$/, '') }))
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
  const names = new Set(stages.value.map(stage => stage.name))
  let number = stages.value.length + 1
  while (names.has(`阶段 ${number}`)) number += 1
  stages.value.push({ id: crypto.randomUUID(), name: `阶段 ${number}`, gift: '0' })
}
function removeStage(id: string) {
  stages.value = stages.value.filter(stage => stage.id !== id)
}
async function save() {
  if (disabled.value || invalidGift.value || !plan.value) return
  const discountValue = discount.value
  if (discountValue == null || discountValue <= 0 || discountValue > 10) { message.error('请填写商品折扣'); return }
  if (stages.value.some(stage => !stage.name.trim())) {
    message.error('请填写阶段名称'); return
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
      stages: stages.value.map(stage => ({ id: stage.id, name: stage.name.trim(), gift: stage.gift })),
      skuPrices,
    })
    if (request === generation) { apply(value); emit('saved'); message.success('已保存') }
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
        <NButton v-if="canEdit" type="primary" size="small" :loading="saving" :disabled="loading || invalidGift" @click="save">保存方案</NButton>
        <NButton text :disabled="saving" @click="emit('close')">返回货源匹配</NButton>
      </NSpace>
    </template>
    <NAlert v-if="error" type="error">{{ error }} <NButton text type="primary" @click="load">重试</NButton></NAlert>
    <div v-else-if="loading">加载定价中</div>
    <div v-else-if="plan" class="pricing-body">
      <NAlert v-if="plan.status === 'needs_review'" type="warning">旧 SKU 的优惠方案有差异，请设置商品统一优惠。</NAlert>
      <NAlert v-if="plan.transferPending" type="warning">转入商品库待确认，当前方案暂不可编辑。</NAlert>
      <NAlert v-if="plan.skus.some(sku => sku.pricingCorrectionStale)" type="warning">部分 SKU 的定价修正已过期，请重新核对商品库价格。</NAlert>
      <NSpace align="end" justify="space-between" class="pricing-controls">
        <NFormItem label="统一折扣（折）" :show-feedback="false"><NInputNumber v-model:value="discount" :min="0.01" :max="10"
          :precision="2" size="small" :disabled="disabled" :input-props="{ 'aria-label': '统一折扣' }" /></NFormItem>
        <NButton v-if="canEdit" size="small" :disabled="disabled || stages.length >= 50" @click="addStage">添加阶段</NButton>
      </NSpace>
      <NGrid v-if="stages.length" class="stage-grid" cols="1 456:2 690:3 924:4 1158:5 1392:6" responsive="self"
        :x-gap="12" :y-gap="8">
        <NGi v-for="(stage, index) in stages" :key="stage.id">
          <NCard size="small" embedded class="stage-card" header-style="column-gap: var(--space-2)">
            <template #header>
              <NInput v-if="canEdit" v-model:value="stage.name" size="small" :maxlength="80" :disabled="disabled"
                placeholder="阶段名称" :input-props="{ 'aria-label': `阶段 ${index + 1} 名称` }" />
              <NEllipsis v-else>{{ stage.name }}</NEllipsis>
            </template>
            <template v-if="canEdit" #header-extra>
              <NButton text type="error" :disabled="disabled" :aria-label="`删除阶段 ${index + 1}`"
                @click="removeStage(stage.id)">删除</NButton>
            </template>
            <NFormItem v-if="canEdit" label="新人礼金（整数元）" size="small" label-placement="top"
              :show-feedback="!validGift(stage.gift)" :validation-status="validGift(stage.gift) ? undefined : 'error'"
              feedback="请填写非负整数，0 表示无礼金">
              <NInput v-model:value="stage.gift" size="small" :disabled="disabled"
                :input-props="{ inputmode: 'numeric', 'aria-label': `阶段 ${index + 1} 新人礼金` }" />
            </NFormItem>
            <NSpace v-else justify="space-between" align="center">
              <NText depth="3">新人礼金</NText>
              <NText>{{ money(cents(stage.gift)) }}</NText>
            </NSpace>
          </NCard>
        </NGi>
      </NGrid>
      <NText v-else depth="3">暂无新人礼金阶段</NText>
      <NSpace class="profit-heading" align="center" justify="space-between">
        <NSpace align="center"><strong>SKU 利润</strong><NText depth="3">已扣 8% 平台费</NText></NSpace>
        <NText v-if="losses" type="error">{{ losses }} 个 SKU 有阶段毛利为负</NText>
      </NSpace>
      <DataTable class="profit-table" :columns="columns" :data="pricingRows" :row-key="row => (row as PricingRow).skuId"
        :scroll-x="profitWidth" show-header-when-empty empty-description="暂无 SKU" />
    </div>
  </NCard>
</template>

<style scoped>
.pricing-plan { min-height: 0; flex: 1; }
.pricing-body { min-height: 0; flex: 1; overflow: auto; }
.pricing-controls { margin-block: var(--space-2); }
.profit-heading { margin-block: var(--space-4) var(--space-2); }
.profit-table :deep(.profit-line) {
  overflow: hidden;
  line-height: var(--control-height-compact);
  font-variant-numeric: tabular-nums;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
