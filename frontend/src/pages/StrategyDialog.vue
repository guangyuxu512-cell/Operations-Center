<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { NButton, NForm, NFormItem, NInput, NInputNumber, NModal, NSelect, NSpace, NSwitch, NTreeSelect, useMessage } from 'naive-ui'
import type { TreeSelectOption } from 'naive-ui'
import { api, type CategoryNode, type CategoryQuery, type Group, type SelectionShop, type Strategy } from '@/api'

const props = withDefaults(defineProps<{ show: boolean; strategy: Strategy | null; canLoad: boolean; shops: SelectionShop[]; shopsLoading: boolean; shopsError: string; groups?: Group[] }>(), { groups: () => [] })
const emit = defineEmits<{ 'update:show': [value: boolean]; saved: []; 'reload-shops': [] }>()
const message = useMessage()
const name = ref('')
const selectedShopId = ref<string | null>(null)
const categoryKey = ref<string | null>(null)
const options = ref<TreeSelectOption[]>([])
const categoryLoading = ref(false)
const categoryError = ref('')
const period = ref('7d')
const brand = ref('all')
const priceMode = ref('all')
const priceAbove = ref('')
const priceBelow = ref('')
const rankFrom = ref<number | null>(1)
const rankTo = ref<number | null>(10)
const firstListedOnly = ref(false)
const enabled = ref(true)
const autoWriteback = ref(false)
const targetGroupId = ref<string | null>(null)
const targetOptions = computed(() => props.groups.map(group => ({ label:group.name, value:group.groupId })))
const aiCriteria = ref('')
const saving = ref(false)
let generation = 0
let lastCategoryShop: string | null = null

const periods = [{ label: '实时', value: 'realtime' }, { label: '近 1 天', value: '1d' },
  { label: '近 7 天', value: '7d' }, { label: '近 30 天', value: '30d' }]
const brands = [{ label: '不限', value: 'all' }, { label: '知名品牌', value: 'known' }, { label: '非知名品牌', value: 'unknown' }]
const prices = [{ label: '不限', value: 'all' }, { label: '自定义', value: 'custom' }]
const categoryPlaceholder = computed(() => categoryLoading.value ? '正在获取类目'
  : !selectedShopId.value ? '先选择店铺' : props.shopsLoading ? '正在加载店铺'
  : !selectedShopAvailable.value ? '所选店铺当前不可用' : categoryError.value || '选择类目')
const shopReason: Record<string, string> = { WORKER_OFFLINE: '设备离线', SKILL_UNAVAILABLE: '选品技能不可用',
  INVENTORY_UNAVAILABLE: '店铺清单不可用', SESSION_UNAVAILABLE: '店铺会话不可用', COMPASS_UNVERIFIED: '罗盘会话未验证' }
const shopOptions = computed(() => props.shops.map(shop => ({
  label: `${shop.shopName || shop.platformShopId}${shop.available ? '' : `（${shopReason[shop.reason ?? ''] ?? '当前不可用'}）`}`,
  value: shop.platformShopId, disabled: !shop.available,
})))
const selectedShopAvailable = computed(() => props.shops.some(shop => shop.platformShopId === selectedShopId.value && shop.available))

function categoryFailure(query: CategoryQuery): string {
  const labels: Record<string, string> = { SHOP_SESSION_EXPIRED: '店铺登录状态失效',
    RPA_SESSION_UNAVAILABLE: 'Worker 无法读取店铺会话', PLATFORM_REQUEST_FAILED: '罗盘连接失败',
    PLATFORM_BUSINESS_REJECTED: '平台拒绝请求', PLATFORM_RESPONSE_INVALID: '平台返回异常' }
  const label = query.errorCode ? labels[query.errorCode] ?? '类目获取失败' : '类目获取失败'
  return query.platformCode === null || query.platformCode === undefined ? label : `${label}（${query.platformCode}）`
}

function treeOptions(data: NonNullable<CategoryQuery['data']>): TreeSelectOption[] {
  if (!Array.isArray(data.nodes)) return []
  const wrapped = data.nodes.some(node => node.category_id === data.industry_id)
  const roots: CategoryNode[] = wrapped ? data.nodes : data.industry_id
    ? [{ category_id: data.industry_id, name: data.industry_name || data.industry_id, children: data.nodes }] : []
  function build(node: CategoryNode, path: string[]): TreeSelectOption {
    const next = [...path, node.category_id]
    return { key: next.join('/'), label: node.name,
      children: next.length < 4 && Array.isArray(node.children) && node.children.length
        ? node.children.map(child => build(child, next)) : undefined }
  }
  return roots.map(root => build(root, []))
}

async function loadCategories() {
  const current = ++generation
  options.value = []
  categoryError.value = ''
  const shopId = selectedShopId.value
  if (!props.canLoad || !shopId || !selectedShopAvailable.value) return
  lastCategoryShop = shopId
  categoryLoading.value = true
  try {
    let query = await api.requestCategories(shopId)
    for (let attempt = 0; attempt < 45 && current === generation && !['success', 'failed'].includes(query.state); attempt++) {
      await new Promise(resolve => window.setTimeout(resolve, 2000))
      if (current !== generation) return
      query = await api.categories(query.queryId)
    }
    if (current !== generation) return
    if (query.state === 'failed') throw new Error(categoryFailure(query))
    if (query.state !== 'success' || !query.data) throw new Error('类目获取超时')
    options.value = treeOptions(query.data)
    if (!options.value.length) throw new Error('类目数据不可用')
  } catch (error) {
    if (current === generation) categoryError.value = error instanceof Error ? error.message : '类目获取失败'
  } finally {
    if (current === generation) categoryLoading.value = false
  }
}

function selectShop(value: string | null) {
  if (value === selectedShopId.value) return
  generation++; categoryLoading.value = false
  selectedShopId.value = value
  categoryKey.value = null; options.value = []; categoryError.value = ''; lastCategoryShop = null
  if (value && selectedShopAvailable.value) void loadCategories()
}

watch(() => props.show, show => {
  if (!show) { generation++; categoryLoading.value = false; return }
  const c = props.strategy?.conditions ?? {}
  name.value = props.strategy?.name ?? ''
  selectedShopId.value = typeof c.platformShopId === 'string' ? c.platformShopId : null
  options.value = []; categoryError.value = ''; lastCategoryShop = null
  const ids = Array.isArray(c.categoryIds) ? c.categoryIds.map(String) : []
  categoryKey.value = typeof c.industryId === 'string' && ids.length ? [c.industryId, ...ids].join('/') : null
  period.value = typeof c.period === 'string' ? c.period : '7d'
  brand.value = typeof c.brand === 'string' ? c.brand : 'all'
  priceMode.value = typeof c.priceMode === 'string' ? c.priceMode : 'all'
  priceAbove.value = typeof c.priceAbove === 'string' ? c.priceAbove : ''
  priceBelow.value = typeof c.priceBelow === 'string' ? c.priceBelow : ''
  rankFrom.value = typeof c.rankFrom === 'number' ? c.rankFrom : 1
  rankTo.value = typeof c.rankTo === 'number' ? c.rankTo : 10
  firstListedOnly.value = c.firstListedOnly === true
  enabled.value = props.strategy?.enabled ?? true
  autoWriteback.value = props.strategy?.autoWriteback ?? false
  targetGroupId.value = props.strategy?.targetGroupId ?? props.groups.find(group => group.purpose === 'ready')?.groupId ?? null
  aiCriteria.value = typeof c.aiCriteria === 'string' ? c.aiCriteria : ''
  if (!props.shopsLoading && selectedShopAvailable.value) void loadCategories()
}, { immediate: true })
watch([() => props.shops, () => props.shopsLoading, () => props.canLoad], () => {
  if (props.show && !props.shopsLoading && selectedShopId.value && selectedShopAvailable.value
      && lastCategoryShop !== selectedShopId.value) void loadCategories()
})
watch(() => props.groups, groups => {
  if (props.show && !targetGroupId.value) targetGroupId.value = groups.find(group => group.purpose === 'ready')?.groupId ?? null
})
onBeforeUnmount(() => { generation++ })

async function save() {
  const path = categoryKey.value?.split('/') ?? []
  if (!name.value.trim() || !selectedShopId.value || path.length < 2 || path.length > 4 || !rankFrom.value || !rankTo.value) {
    message.error('请选择店铺并填写策略名称、类目和排名范围')
    return
  }
  if (rankFrom.value > rankTo.value) { message.error('排名范围无效'); return }
  if (autoWriteback.value && !targetGroupId.value) { message.error('请选择目标分组'); return }
  if (priceMode.value === 'custom' && (!/^\d{1,10}(\.\d{1,2})?$/.test(priceAbove.value)
      || !/^\d{1,10}(\.\d{1,2})?$/.test(priceBelow.value) || Number(priceAbove.value) > Number(priceBelow.value))) {
    message.error('价格范围无效'); return
  }
  const conditions = { ...(props.strategy?.conditions ?? {}), platformShopId: selectedShopId.value, channel: 'short-video', industryId: path[0],
    categoryIds: path.slice(1), period: period.value, brand: brand.value, priceMode: priceMode.value,
    priceAbove: priceMode.value === 'custom' ? priceAbove.value : null,
    priceBelow: priceMode.value === 'custom' ? priceBelow.value : null,
    rankFrom: rankFrom.value, rankTo: rankTo.value, firstListedOnly: firstListedOnly.value,
    aiCriteria: aiCriteria.value.trim() || null }
  saving.value = true
  try {
    if (props.strategy) await api.updateStrategy(props.strategy, name.value.trim(), conditions, enabled.value, targetGroupId.value, autoWriteback.value)
    else await api.createStrategy(name.value.trim(), conditions, enabled.value, targetGroupId.value, autoWriteback.value)
    message.success('已保存')
    emit('update:show', false)
    emit('saved')
  } catch (error) { message.error(error instanceof Error ? error.message : '保存失败') }
  finally { saving.value = false }
}
</script>

<template>
  <NModal :show="show" preset="dialog" :title="strategy ? '编辑策略' : '新建策略'" @update:show="emit('update:show', $event)">
    <NForm label-placement="top" class="strategy-form">
      <NFormItem label="策略名称"><NInput v-model:value="name" maxlength="120" /></NFormItem>
      <NFormItem label="店铺">
        <NSpace vertical style="width: 100%">
          <NSelect :value="selectedShopId" :options="shopOptions" :loading="shopsLoading"
            :disabled="!canLoad" placeholder="选择 Worker 映射店铺" @update:value="selectShop" />
          <span v-if="shopsError" class="error-hint">{{ shopsError }}</span>
          <NButton v-if="shopsError" text type="primary" @click="emit('reload-shops')">重新加载店铺</NButton>
        </NSpace>
      </NFormItem>
      <NFormItem label="类目">
        <NSpace vertical style="width: 100%">
          <NTreeSelect v-model:value="categoryKey" :options="options" :loading="categoryLoading" :disabled="!selectedShopId" :placeholder="categoryPlaceholder" />
          <NButton v-if="categoryError" text type="primary" @click="loadCategories">重新获取</NButton>
        </NSpace>
      </NFormItem>
      <div class="form-pair">
        <NFormItem label="日期"><NSelect v-model:value="period" :options="periods" /></NFormItem>
        <NFormItem label="品牌"><NSelect v-model:value="brand" :options="brands" /></NFormItem>
      </div>
      <NFormItem label="价格"><NSelect v-model:value="priceMode" :options="prices" /></NFormItem>
      <div v-if="priceMode === 'custom'" class="form-pair">
        <NFormItem label="最低价格（元）"><NInput v-model:value="priceAbove" /></NFormItem>
        <NFormItem label="最高价格（元）"><NInput v-model:value="priceBelow" /></NFormItem>
      </div>
      <div class="form-pair">
        <NFormItem label="起始排名"><NInputNumber v-model:value="rankFrom" :min="1" :max="200" /></NFormItem>
        <NFormItem label="结束排名"><NInputNumber v-model:value="rankTo" :min="1" :max="200" /></NFormItem>
      </div>
      <div class="form-pair">
        <NFormItem label="首次上榜"><NSwitch v-model:value="firstListedOnly" /></NFormItem>
        <NFormItem label="启用"><NSwitch v-model:value="enabled" /></NFormItem>
      </div>
      <div class="form-pair">
        <NFormItem label="目标分组"><NSelect v-model:value="targetGroupId" :options="targetOptions" placeholder="待采集" /></NFormItem>
        <NFormItem label="自动入池"><NSwitch v-model:value="autoWriteback" /></NFormItem>
      </div>
      <NFormItem label="AI 判断条件"><NInput v-model:value="aiCriteria" type="textarea" maxlength="2000" /></NFormItem>
    </NForm>
    <template #action><NSpace><NButton @click="emit('update:show', false)">取消</NButton>
      <NButton type="primary" :loading="saving" @click="save">保存</NButton></NSpace></template>
  </NModal>
</template>

<style scoped>
.error-hint { color: var(--error-color, #d03050); }
.strategy-form { max-height: min(70vh, 700px); overflow-y: auto; padding-right: 4px; }
.form-pair { display: grid; grid-template-columns: 1fr 1fr; gap: var(--space-3); }
</style>
