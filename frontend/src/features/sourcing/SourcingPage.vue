<script setup lang="ts">
import { computed, h, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NButton, NFormItem, NImage, NInput, NInputNumber, NModal, NPopconfirm, NSelect, NSpace, NTag, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'

import { api, type Candidate, type Capabilities } from '@/api'
import DataTable from '@/shared/components/DataTable.vue'
import { collectionLabels } from '@/features/collection/status'
import { sourcingApi, type AiSourcingDraft, type MatchEdit, type Offer, type SourcePlatform, type SourceProduct, type SkuMatch, type Workspace } from './api'
import SkuImage from './SkuImage.vue'

type Sku = SourceProduct['skus'][number]
const props = defineProps<{ candidateId?: string; embedded?: boolean; initialPermissions?: string[]; initialCapabilities?: Capabilities }>()
const emit = defineEmits<{ 'candidate-update': [candidate: Candidate] }>()
const route = useRoute(), router = useRouter(), message = useMessage()
const candidateId = computed(() => props.candidateId || String(route.params.candidateId ?? ''))
const permissions = ref(new Set<string>())
const capabilities = ref<Capabilities>({ selectionExecution: false, centralSchedule: false, collector: false })
const workspace = ref<Workspace | null>(null), product = ref<SourceProduct | null>(null)
const aiDraft = ref<AiSourcingDraft | null>(null)
const loading = ref(false), productLoading = ref(false), collecting = ref(false)
const error = ref(''), productError = ref(''), productState = ref<'unknown' | 'available' | 'not_found'>('unknown')
const aiDraftError = ref('')
let generation = 0
const can = (permission: string) => permissions.value.has(permission)
const offerOptions = computed(() => (workspace.value?.offers ?? []).map(offer => ({
  label: `${platformLabel(offer.platform)} · ${offer.title || offer.url}`, value: offer.offerId,
})))
const offerById = computed(() => new Map((workspace.value?.offers ?? []).map(offer => [offer.offerId, offer])))
const skuIds = computed(() => new Set((product.value?.skus ?? []).map(sku => sku.skuId)))
const aiSkuById = computed(() => new Map((aiDraft.value?.skus ?? []).map(sku => [sku.skuId, sku])))

function platformLabel(value: SourcePlatform) {
  return value === 'pinduoduo' ? '拼多多' : value === '1688' ? '1688' : '其他'
}
function safeLink(value: string | null | undefined) {
  if (!value) return null
  try {
    const url = new URL(value)
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null
  } catch { return null }
}
function sourceStatus(match: SkuMatch) {
  if (productState.value === 'not_found') return '原商品不可用'
  if (productState.value === 'unknown') return match.selected ? '已选用（未核验）' : '未核验'
  if (productState.value === 'available' && product.value
      && (product.value.productLibraryId !== match.libraryProductId || !skuIds.value.has(match.skuId))) return '原 SKU 已变化'
  return match.selected ? '已选用' : '备选'
}
function formatTime(value: number | null) {
  return value ? new Date(value * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '—'
}

async function loadWorkspace(id = candidateId.value, current = generation) {
  try {
    const result = await sourcingApi.workspace(id)
    if (current === generation) { workspace.value = result; error.value = ''; emit('candidate-update', result.candidate) }
  } catch (failure) {
    if (current === generation) error.value = failure instanceof Error ? failure.message : '加载失败'
  }
}
async function loadProduct(id = candidateId.value, current = generation) {
  if (!can('collection.read')) { productError.value = '没有商品资料读取权限'; return }
  productLoading.value = true
  try {
    const result = await sourcingApi.product(id)
    if (current === generation) { product.value = result.product; productState.value = result.state; productError.value = '' }
  } catch (failure) {
    if (current === generation) { product.value = null; productState.value = 'unknown'; productError.value = failure instanceof Error ? failure.message : '商品库暂不可用' }
  } finally { if (current === generation) productLoading.value = false }
}
async function loadAiDraft(id = candidateId.value, current = generation) {
  if (!can('collection.read')) return
  try {
    const result = await sourcingApi.aiDraft(id)
    if (current === generation) { aiDraft.value = result; aiDraftError.value = '' }
  } catch (failure) {
    if (current === generation) { aiDraft.value = null; aiDraftError.value = failure instanceof Error ? failure.message : 'AI 匹配读取失败' }
  }
}
async function initialize(id: string) {
  const current = ++generation
  workspace.value = null; product.value = null; aiDraft.value = null; productState.value = 'unknown'; error.value = ''; productError.value = ''; aiDraftError.value = ''
  loading.value = true
  try {
    if (props.initialPermissions && props.initialCapabilities) {
      permissions.value = new Set(props.initialPermissions); capabilities.value = props.initialCapabilities
    } else {
      const [info, caps] = await Promise.all([api.permissions(), api.capabilities()]) as [{ items: { id: string; canGrant: boolean }[] }, Capabilities]
      if (current !== generation) return
      permissions.value = new Set(info.items.filter(item => item.canGrant).map(item => item.id)); capabilities.value = caps
    }
    await Promise.all([loadWorkspace(id, current), loadProduct(id, current), loadAiDraft(id, current)])
  } catch (failure) {
    if (current === generation) error.value = failure instanceof Error ? failure.message : '加载失败'
  } finally { if (current === generation) loading.value = false }
}
watch(candidateId, id => { if (id) void initialize(id) }, { immediate: true })
onBeforeUnmount(() => { generation++ })

const offerModal = ref(false), editingOffer = ref<Offer | null>(null), offerSaving = ref(false)
const offerForm = ref<{ platform: SourcePlatform; url: string; title: string }>({ platform: 'pinduoduo', url: '', title: '' })
const editingOfferHasMatches = computed(() => !!editingOffer.value && (workspace.value?.matches ?? []).some(row => row.offerId === editingOffer.value?.offerId))
function openOffer(offer?: Offer) {
  editingOffer.value = offer ?? null
  offerForm.value = offer ? { platform: offer.platform, url: offer.url, title: offer.title } : { platform: 'pinduoduo', url: '', title: '' }
  offerModal.value = true
}
function importPreviousSource() {
  const url = safeLink(workspace.value?.previousSource.reference)
  if (!url) return
  editingOffer.value = null
  offerForm.value = { platform: 'other', url, title: '' }
  offerModal.value = true
}
async function saveOffer() {
  if (!offerForm.value.url.trim() || offerSaving.value) return
  if (!safeLink(offerForm.value.url.trim())) { message.error('请输入有效的货源链接'); return }
  offerSaving.value = true
  try {
    const data = { ...offerForm.value, url: offerForm.value.url.trim(), title: offerForm.value.title.trim() }
    if (editingOffer.value) await sourcingApi.editOffer(candidateId.value, editingOffer.value.offerId, data)
    else await sourcingApi.addOffer(candidateId.value, data)
    offerModal.value = false; await loadWorkspace(); message.success('已保存')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { offerSaving.value = false }
}
async function removeOffer(offer: Offer) {
  try { await sourcingApi.deleteOffer(candidateId.value, offer.offerId); await loadWorkspace(); message.success('已删除') }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '删除失败') }
}

const matchModal = ref(false), editingMatch = ref<SkuMatch | null>(null), matchSku = ref<Sku | null>(null), matchSaving = ref(false)
const matchOfferId = ref<string | null>(null)
const matchForm = ref({ sourceSpec: '', unitPrice: '', quantity: 1, shipping: '' })
function openMatch(sku: Sku) {
  editingMatch.value = null; matchSku.value = sku; matchOfferId.value = workspace.value?.offers[0]?.offerId ?? null
  matchForm.value = { sourceSpec: '', unitPrice: '', quantity: 1, shipping: '' }; matchModal.value = true
}
function editMatch(row: SkuMatch) {
  editingMatch.value = row; matchSku.value = null; matchOfferId.value = row.offerId
  matchForm.value = { sourceSpec: row.sourceSpec, unitPrice: row.unitPrice ?? '', quantity: row.quantity, shipping: row.shipping ?? '' }
  matchModal.value = true
}
function money(value: string) {
  const trimmed = value.trim()
  if (!trimmed) return null
  if (!/^\d{1,10}(?:\.\d{1,2})?$/.test(trimmed)) throw new Error('价格格式不正确')
  return trimmed
}
async function saveMatch() {
  if (!matchForm.value.sourceSpec.trim() || !matchOfferId.value || matchSaving.value) return
  matchSaving.value = true
  try {
    if (!Number.isInteger(matchForm.value.quantity) || matchForm.value.quantity < 1 || matchForm.value.quantity > 100000)
      throw new Error('货源份数必须是 1 到 100000 的整数')
    const data: MatchEdit = { sourceSpec: matchForm.value.sourceSpec.trim(), unitPrice: money(matchForm.value.unitPrice),
      quantity: matchForm.value.quantity, shipping: money(matchForm.value.shipping) }
    if (editingMatch.value) await sourcingApi.editMatch(candidateId.value, editingMatch.value.matchId, data)
    else if (product.value && matchSku.value) await sourcingApi.addMatch(candidateId.value, matchOfferId.value,
      { ...data, libraryProductId: product.value.productLibraryId, skuId: matchSku.value.skuId })
    else throw new Error('请先读取商品 SKU')
    matchModal.value = false; await loadWorkspace(); message.success('已保存')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { matchSaving.value = false }
}
async function toggleMatch(row: SkuMatch) {
  try { await sourcingApi.selectMatch(candidateId.value, row.matchId, !row.selected); await loadWorkspace() }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '操作失败') }
}
async function removeMatch(row: SkuMatch) {
  try { await sourcingApi.deleteMatch(candidateId.value, row.matchId); await loadWorkspace(); message.success('已删除') }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '删除失败') }
}
async function collect() {
  if (collecting.value) return
  collecting.value = true
  try { await api.submitCollection(candidateId.value); await loadWorkspace(); message.success('已提交采集') }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '提交失败') }
  finally { collecting.value = false }
}
async function refreshCollection() {
  try { await api.collectionStatus(candidateId.value); await Promise.all([loadWorkspace(), loadProduct(), loadAiDraft()]) }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '状态读取失败') }
}
async function refreshProduct() { await Promise.all([loadProduct(), loadAiDraft()]) }

const skuColumns = computed<DataTableColumns<Sku>>(() => [
  { title: '商品规格', key: 'name', minWidth: 150, render: row => h('div', { class: 'sku-cell' }, [
    h(SkuImage, { candidateId: candidateId.value, url: row.imageUrl, position: row.imageIndex }),
    h('span', row.name || row.skuId),
  ]) },
  { title: '商品价格', key: 'price', width: 110, render: row => row.price == null ? '—' : `¥${row.price}` },
  { title: '货源', key: 'selected', width: 150, render: row => {
    const match = workspace.value?.matches.find(item => item.selected && item.libraryProductId === product.value?.productLibraryId && item.skuId === row.skuId)
    return match ? `${platformLabel(offerById.value.get(match.offerId)?.platform ?? 'other')} · ${match.sourceSpec}` : '待匹配'
  } },
  ...(aiDraft.value ? [{ title: 'AI 匹配', key: 'ai-match', minWidth: 180, render: (row: Sku) => {
    const match = aiSkuById.value.get(row.skuId)
    if (!match) return '—'
    if (aiDraft.value?.stale) return '采集资料已变化，待核对'
    const status = match.status === 'matched' ? '已匹配' : match.status === 'not_found' ? '未找到' : '待确认'
    return h('div', [h('div', status),
      ...(match.supplierSpec ? [h('div', { class: 'muted' }, match.supplierSpec)] : []),
      ...(match.unitPrice != null ? [h('div', { class: 'muted' }, `代发 ¥${match.unitPrice}`)] : []),
      ...(match.salePrice != null ? [h('div', { class: 'muted' }, `售价 ¥${match.salePrice}`)] : []),
      ...(match.reason ? [h('div', { class: 'muted' }, match.reason)] : [])])
  } }] : []),
  { title: '操作', key: 'actions', width: 100, render: row => can('candidate.source')
    ? h(NButton, { text: true, type: 'primary', disabled: !offerOptions.value.length, onClick: () => openMatch(row) }, { default: () => '对应货源' }) : null },
])
const offerColumns = computed<DataTableColumns<Offer>>(() => [
  { title: '平台', key: 'platform', width: 90, render: row => platformLabel(row.platform) },
  { title: '货源', key: 'title', minWidth: 180, render: row => {
    const link = safeLink(row.url)
    return link ? h('a', { href: link, target: '_blank', rel: 'noopener noreferrer' }, row.title || '打开链接') : '链接无效'
  } },
  { title: '对应', key: 'count', width: 80, render: row => `${workspace.value?.matches.filter(match => match.offerId === row.offerId).length ?? 0} 项` },
  { title: '操作', key: 'actions', width: 125, render: row => can('candidate.source') ? h(NSpace, { size: 10 }, { default: () => [
    h(NButton, { text: true, type: 'primary', onClick: () => openOffer(row) }, { default: () => '编辑' }),
    h(NPopconfirm, { onPositiveClick: () => removeOffer(row) }, { trigger: () => h(NButton, { text: true, type: 'error' }, { default: () => '删除' }), default: () => '删除该链接及其 SKU 对应关系？' }),
  ] }) : null },
])
const matchColumns = computed<DataTableColumns<SkuMatch>>(() => [
  { title: '商品 SKU', key: 'skuName', minWidth: 140, render: row => row.skuName || row.skuId },
  { title: '货源', key: 'offerId', minWidth: 120, render: row => {
    const offer = offerById.value.get(row.offerId), link = safeLink(offer?.url)
    return offer && link ? h('a', { href: link, target: '_blank', rel: 'noopener noreferrer' }, offer.title || platformLabel(offer.platform)) : '—'
  } },
  { title: '货源规格', key: 'sourceSpec', minWidth: 130 },
  { title: '采购费用', key: 'price', width: 190, render: row => h('div', [
    h('div', row.unitPrice == null ? '单价未知' : `¥${row.unitPrice} × ${row.quantity} = ¥${row.goodsCost}`),
    h('div', { class: 'muted' }, row.shipping == null ? '运费未知' : `运费 ¥${row.shipping} · 合计 ${row.totalCost == null ? '未知' : `¥${row.totalCost}`}`),
  ]) },
  { title: '记录时间', key: 'priceRecordedAt', width: 155, render: row => formatTime(row.priceRecordedAt) },
  { title: '状态', key: 'selected', width: 120, render: row => h(NTag, { bordered: false, size: 'small',
    type: ['原 SKU 已变化', '原商品不可用', '已选用（未核验）'].includes(sourceStatus(row)) ? 'warning' : row.selected ? 'success' : 'default' }, { default: () => sourceStatus(row) }) },
  { title: '操作', key: 'actions', width: 170, render: row => can('candidate.source') ? h(NSpace, { size: 10 }, { default: () => [
    h(NButton, { text: true, type: 'primary', disabled: !row.selected && (productState.value !== 'available' || sourceStatus(row) === '原 SKU 已变化'), onClick: () => toggleMatch(row) }, { default: () => row.selected ? '取消选用' : '选用' }),
    h(NButton, { text: true, type: 'primary', onClick: () => editMatch(row) }, { default: () => '编辑' }),
    h(NPopconfirm, { onPositiveClick: () => removeMatch(row) }, { trigger: () => h(NButton, { text: true, type: 'error' }, { default: () => '删除' }), default: () => '删除这条对应关系？' }),
  ] }) : null },
])
</script>

<template>
  <div class="page-container sourcing-page" :class="{ 'sourcing-page--embedded': embedded }">
    <header v-if="!embedded" class="page-heading">
      <NSpace align="center"><NButton text type="primary" @click="router.push('/selection')">返回候选池</NButton><strong>货源匹配</strong></NSpace>
      <span v-if="workspace">商品 ID：{{ workspace.candidate.productId }}</span>
    </header>
    <div v-if="error" class="panel error">{{ error }} <NButton text type="primary" @click="initialize(candidateId)">重试</NButton></div>
    <template v-else-if="workspace">
      <div class="overview panel">
        <NImage v-if="product?.imageUrl || workspace.candidate.imageUrl" :src="product?.imageUrl || workspace.candidate.imageUrl || ''" :width="56" :height="56" object-fit="cover" />
        <div><strong>{{ product?.title || workspace.candidate.productId }}</strong><div v-if="embedded" class="muted">商品 ID：{{ workspace.candidate.productId }}</div><div class="muted">{{ workspace.candidate.categoryPath.join(' / ') || '—' }}</div>
          <div v-if="can('collection.read')" class="muted">{{ workspace.candidate.collection ? (collectionLabels[workspace.candidate.collection.itemStatus || ''] || collectionLabels[workspace.candidate.collection.state] || workspace.candidate.collection.state) : '未提交采集' }}</div></div>
        <NSpace class="overview__actions">
          <NButton v-if="can('collection.submit') && capabilities.collector && !workspace.candidate.collection?.taskId" size="small" :loading="collecting" @click="collect">采集商品</NButton>
          <NButton v-if="can('collection.read') && workspace.candidate.collection?.taskId" size="small" @click="refreshCollection">刷新采集状态</NButton>
          <NButton v-if="can('collection.read')" size="small" :loading="productLoading" @click="refreshProduct()">刷新商品</NButton>
        </NSpace>
      </div>
      <div class="sourcing-grid">
        <section class="panel list-panel">
          <div class="panel-title"><strong>商品 SKU</strong><NSpace align="center"><a v-if="safeLink(aiDraft?.offerUrl)" :href="safeLink(aiDraft?.offerUrl) || ''" target="_blank" rel="noopener noreferrer">AI 货源</a><NTag v-if="aiDraft?.stale" size="small" type="warning">采集资料已变化</NTag><span class="muted">{{ product?.skus.length ?? 0 }} 项</span></NSpace></div>
          <div v-if="aiDraftError" class="muted">AI 匹配读取失败：{{ aiDraftError }}</div>
          <div v-if="productError" class="muted">{{ productError }}</div>
          <div v-else-if="productState === 'not_found'" class="muted">商品库暂无该商品</div>
          <DataTable v-else :columns="skuColumns" :data="product?.skus ?? []" :loading="productLoading" :row-key="row => (row as Sku).skuId" :scroll-x="aiDraft ? 680 : 500" viewport="fill" empty-description="暂无 SKU" />
          <div v-if="product?.skuImages.length" class="sku-gallery"><div class="muted">规格图片</div><div class="sku-gallery__images">
            <SkuImage v-for="(image, index) in product.skuImages" :key="index" :candidate-id="candidateId" :url="image.imageUrl" :position="image.imageIndex" />
          </div></div>
        </section>
        <section class="panel list-panel">
          <div class="panel-title"><strong>货源链接</strong><NButton v-if="can('candidate.source')" size="small" type="primary" @click="openOffer()">添加货源</NButton></div>
          <DataTable :columns="offerColumns" :data="workspace.offers" :row-key="row => (row as Offer).offerId" :scroll-x="500" viewport="fill" show-header-when-empty empty-description="暂无货源" />
          <div v-if="workspace.previousSource.reference" class="legacy muted">原有货源：<a v-if="safeLink(workspace.previousSource.reference)" :href="safeLink(workspace.previousSource.reference) || ''" target="_blank" rel="noopener noreferrer">{{ workspace.previousSource.reference }}</a><span v-else>{{ workspace.previousSource.reference }}</span>
            <NButton v-if="can('candidate.source') && safeLink(workspace.previousSource.reference)" text type="primary" @click="importPreviousSource">加入货源</NButton>
          </div>
        </section>
      </div>
      <section class="panel list-panel matches-panel">
        <div class="panel-title"><strong>SKU 对应</strong><span class="muted">{{ workspace.matches.length }} 项</span></div>
        <DataTable :columns="matchColumns" :data="workspace.matches" :scroll-x="1000" :row-key="row => (row as SkuMatch).matchId" viewport="fill" show-header-when-empty empty-description="暂无对应关系" />
      </section>
    </template>
    <div v-else-if="loading" class="panel muted">加载中</div>

    <NModal v-model:show="offerModal" preset="dialog" :title="editingOffer ? '编辑货源' : '添加货源'">
      <NFormItem label="平台"><NSelect v-model:value="offerForm.platform" :disabled="editingOfferHasMatches" :options="[{ label: '拼多多', value: 'pinduoduo' }, { label: '1688', value: '1688' }, { label: '其他', value: 'other' }]" /></NFormItem>
      <NFormItem label="商品链接"><NInput v-model:value="offerForm.url" :disabled="editingOfferHasMatches" maxlength="2048" placeholder="https://..." /></NFormItem>
      <NFormItem label="备注名称"><NInput v-model:value="offerForm.title" maxlength="200" /></NFormItem>
      <template #action><NSpace><NButton @click="offerModal = false">取消</NButton><NButton type="primary" :loading="offerSaving" :disabled="!offerForm.url.trim()" @click="saveOffer">保存</NButton></NSpace></template>
    </NModal>
    <NModal v-model:show="matchModal" preset="dialog" :title="editingMatch ? '编辑对应关系' : '对应货源'">
      <NFormItem label="商品 SKU"><span>{{ editingMatch?.skuName || matchSku?.name }}</span></NFormItem>
      <NFormItem label="货源"><NSelect v-model:value="matchOfferId" :disabled="!!editingMatch" :options="offerOptions" /></NFormItem>
      <NFormItem label="货源规格"><NInput v-model:value="matchForm.sourceSpec" :disabled="editingMatch?.selected" maxlength="300" /></NFormItem>
      <NFormItem label="货源单价（元／份）"><NInput v-model:value="matchForm.unitPrice" placeholder="未知可留空" /></NFormItem>
      <NFormItem label="所需货源份数"><NInputNumber v-model:value="matchForm.quantity" :min="1" :max="100000" :precision="0" /></NFormItem>
      <NFormItem label="运费（元）"><NInput v-model:value="matchForm.shipping" placeholder="未知可留空" /></NFormItem>
      <template #action><NSpace><NButton @click="matchModal = false">取消</NButton><NButton type="primary" :loading="matchSaving" :disabled="!matchForm.sourceSpec.trim() || !matchOfferId" @click="saveMatch">保存</NButton></NSpace></template>
    </NModal>
  </div>
</template>

<style scoped>
.sourcing-page { display: flex; height: 100%; min-height: 0; flex-direction: column; gap: var(--space-4); min-width: 0; }
.sourcing-page--embedded { flex: 1; padding: 0; }
.page-heading, .panel-title, .overview { display: flex; align-items: center; justify-content: space-between; gap: var(--space-3); }
.panel { background: var(--bg-surface); border: 1px solid var(--border-subtle); border-radius: var(--radius-card); padding: var(--space-4); min-width: 0; }
.list-panel { display: flex; min-height: 0; flex-direction: column; }
.matches-panel { flex: 2 1 40%; }
.overview { justify-content: flex-start; }
.overview__actions { margin-left: auto; }
.sourcing-grid { display: grid; min-height: 0; flex: 3 1 60%; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); gap: var(--space-4); }
.page-heading, .overview, .panel-title { flex-shrink: 0; }
.panel-title { margin-bottom: var(--space-3); }
.muted { color: var(--text-secondary); font-size: var(--font-size-secondary); }
.legacy { max-height: 68px; flex-shrink: 0; margin-top: var(--space-3); overflow: auto; overflow-wrap: anywhere; }
.sku-gallery { flex-shrink: 0; margin-top: var(--space-3); }
.sku-gallery__images { display: flex; gap: var(--space-2); margin-top: var(--space-2); overflow-x: auto; }
.error { color: var(--color-error, #d03050); }
:deep(.sku-cell) { display: flex; align-items: center; gap: var(--space-2); }
@media (max-width: 1000px) { .overview { flex-wrap: wrap; } }
@media (max-width: 700px) {
  .sourcing-page { height: auto; min-height: 100%; }
  .sourcing-grid { flex: none; grid-template-columns: 1fr; grid-template-rows: repeat(2, minmax(260px, 1fr)); }
  .matches-panel { height: 280px; flex: none; }
}
</style>
