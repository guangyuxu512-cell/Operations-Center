<script setup lang="ts">
import { computed, h, onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NButton, NFormItem, NImage, NInput, NInputNumber, NModal, NPopconfirm, NScrollbar, NSelect, NSpace, NSplit, NTag, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'

import { api, type Candidate, type Capabilities } from '@/api'
import DataTable from '@/shared/components/DataTable.vue'
import { imageRequestProps } from '@/shared/components/product-image'
import { collectionLabels } from '@/features/collection/status'
import { sourcingApi, type AiSourcingDraft, type MatchEdit, type Offer, type SourcePlatform, type SourceProduct, type SkuMatch, type Workspace } from './api'
import SkuImage from './SkuImage.vue'
import SkuCode from './SkuCode.vue'
import PricePlanPanel from './PricePlanPanel.vue'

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
const alternativesModal = ref(false), activeSku = ref<Sku | null>(null)
const pricingSku = ref<Sku | null>(null)
const alternatives = computed(() => (workspace.value?.matches ?? []).filter(match =>
  match.libraryProductId === product.value?.productLibraryId && match.skuId === activeSku.value?.skuId))
const skuMatches = (sku: Sku) => (workspace.value?.matches ?? []).filter(match =>
  match.libraryProductId === product.value?.productLibraryId && match.skuId === sku.skuId)
const selectedMatch = (sku: Sku) => skuMatches(sku).find(match => match.selected)
function showAlternatives(sku: Sku) { activeSku.value = sku; alternativesModal.value = true }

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
  if (match.captureVersion && product.value?.captureVersion && match.captureVersion !== product.value.captureVersion) return '原 SKU 已变化'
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
  workspace.value = null; product.value = null; aiDraft.value = null; pricingSku.value = null; productState.value = 'unknown'; error.value = ''; productError.value = ''; aiDraftError.value = ''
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
    offerModal.value = false; await Promise.all([loadWorkspace(), loadAiDraft()]); message.success('已保存')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { offerSaving.value = false }
}
async function removeOffer(offer: Offer) {
  try { await sourcingApi.deleteOffer(candidateId.value, offer.offerId); await Promise.all([loadWorkspace(), loadAiDraft()]); message.success('已删除') }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '删除失败') }
}

const matchModal = ref(false), editingMatch = ref<SkuMatch | null>(null), matchSku = ref<Sku | null>(null), matchSaving = ref(false)
const matchOfferId = ref<string | null>(null)
const matchForm = ref<{ sourceSpec: string; unitPrice: string; quantity: number; shipping: string; supplierSkuId: string; aiScore: number | null; reason: string }>(
  { sourceSpec: '', unitPrice: '', quantity: 1, shipping: '', supplierSkuId: '', aiScore: null, reason: '' })
function openMatch(sku: Sku) {
  editingMatch.value = null; matchSku.value = sku; matchOfferId.value = workspace.value?.offers[0]?.offerId ?? null
  matchForm.value = { sourceSpec: '', unitPrice: '', quantity: 1, shipping: '', supplierSkuId: '', aiScore: null, reason: '' }; matchModal.value = true
}
function editMatch(row: SkuMatch) {
  editingMatch.value = row; matchSku.value = null; matchOfferId.value = row.offerId
  matchForm.value = { sourceSpec: row.sourceSpec, unitPrice: row.unitPrice ?? '', quantity: row.quantity,
    shipping: row.shipping ?? '', supplierSkuId: row.supplierSkuId ?? '', aiScore: row.aiScore ?? null, reason: row.reason ?? '' }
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
    if (matchForm.value.supplierSkuId.trim() || editingMatch.value?.supplierSkuId)
      data.supplierSkuId = matchForm.value.supplierSkuId.trim() || null
    if (matchForm.value.aiScore !== null || editingMatch.value?.aiScore != null) data.aiScore = matchForm.value.aiScore
    if (matchForm.value.reason.trim() || editingMatch.value?.reason) data.reason = matchForm.value.reason.trim()
    if (editingMatch.value) await sourcingApi.editMatch(candidateId.value, editingMatch.value.matchId, data)
    else if (product.value && matchSku.value) await sourcingApi.addMatch(candidateId.value, matchOfferId.value,
      { ...data, libraryProductId: product.value.productLibraryId, skuId: matchSku.value.skuId })
    else throw new Error('请先读取商品 SKU')
    matchModal.value = false; await Promise.all([loadWorkspace(), loadAiDraft()]); message.success('已保存')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { matchSaving.value = false }
}
async function toggleMatch(row: SkuMatch) {
  try { await sourcingApi.selectMatch(candidateId.value, row.matchId, !row.selected); await Promise.all([loadWorkspace(), loadAiDraft()]) }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '操作失败') }
}
async function removeMatch(row: SkuMatch) {
  try { await sourcingApi.deleteMatch(candidateId.value, row.matchId); await Promise.all([loadWorkspace(), loadAiDraft()]); message.success('已删除') }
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

const priceModal = ref(false), priceSku = ref<Sku | null>(null), priceValue = ref(''), priceSaving = ref(false)
function openPrice(sku: Sku) {
  priceSku.value = sku; priceValue.value = aiSkuById.value.get(sku.skuId)?.salePrice ?? ''; priceModal.value = true
}
async function savePrice() {
  if (!priceSku.value || !aiDraft.value || priceSaving.value) return
  priceSaving.value = true
  try {
    aiDraft.value = await sourcingApi.salePrice(candidateId.value, priceSku.value.skuId, aiDraft.value.captureVersion, money(priceValue.value))
    priceModal.value = false; message.success('已保存')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { priceSaving.value = false }
}
const transferModal = ref(false), transferring = ref(false)
async function transferProduct() {
  if (transferring.value) return
  transferring.value = true
  try {
    await sourcingApi.transfer(candidateId.value)
    transferModal.value = false; message.success('已转入商品库')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '转入失败') }
  finally { transferring.value = false }
}

function sourceSpecCell(spec: string | null | undefined, imageUrl: string | null | undefined) {
  if (!spec && !imageUrl) return '—'
  return h('div', { class: 'sku-cell' }, [
    h(SkuImage, { candidateId: candidateId.value, url: imageUrl ?? null, position: null, alt: '货源 SKU 图片' }),
    h('span', { class: 'sku-cell__clamp', title: spec || '—' }, spec || '—'),
  ])
}

const skuColumns = computed<DataTableColumns<Sku>>(() => [
  { title: '商品 SKU', key: 'name', width: 230, render: row => h('div', { class: 'sku-cell' }, [
    h(SkuImage, { candidateId: candidateId.value, url: row.imageUrl, position: row.imageIndex }),
    h('div', { class: 'sku-cell__body' }, [h('div', { class: 'sku-cell__clamp', title: row.name || row.skuId }, row.name || row.skuId),
      h(SkuCode, { code: row.merchantCode, compact: true })]),
  ]) },
  { title: '当前选用', key: 'selected', minWidth: 140, render: row => {
    const match = selectedMatch(row), offer = match && offerById.value.get(match.offerId)
    const legacy = aiSkuById.value.get(row.skuId)
    const link = safeLink(offer?.url || (legacy?.status === 'matched' ? aiDraft.value?.offerUrl : null))
    const title = offer?.title || platformLabel(offer?.platform ?? '1688')
    return link ? h('a', { href: link, target: '_blank', rel: 'noopener noreferrer', class: 'sku-cell__clamp', title }, title) : '待匹配'
  } },
  { title: 'AI 匹配', key: 'ai-match', minWidth: 95, render: row => {
    const match = selectedMatch(row), ai = aiSkuById.value.get(row.skuId)
    if (aiDraft.value?.stale || (match && sourceStatus(match) === '原 SKU 已变化')) return '采集资料已变化，待核对'
    const status = ai?.status === 'matched' || match ? '已匹配' : ai?.status === 'not_found' ? '未找到' : '待匹配'
    return h('div', [h('div', status), ...(match?.aiScore != null ? [h('div', { class: 'muted' }, match.aiScore + ' 分')] : []),
      ...(ai?.reason ? [h('div', { class: 'muted sku-cell__clamp', title: ai.reason }, ai.reason)] : [])])
  } },
  { title: '货源规格', key: 'spec', minWidth: 150, render: row => {
    const match = selectedMatch(row), ai = aiSkuById.value.get(row.skuId)
    return match ? sourceSpecCell(match.sourceSpec, match.supplierSkuImageUrl)
      : sourceSpecCell(ai?.supplierSpec, ai?.supplierSkuImageUrl)
  } },
  { title: '货源价', key: 'unitPrice', width: 100, render: row => {
    const match = selectedMatch(row), price = match?.unitPrice ?? aiSkuById.value.get(row.skuId)?.unitPrice
    return price == null ? '—' : (match?.priceSource === 'dropship_selector' ? '代发 ¥' : '参考 ¥') + price
  } },
  { title: '运费', key: 'shipping', width: 80, render: row => {
    const shipping = selectedMatch(row)?.shipping ?? aiSkuById.value.get(row.skuId)?.shipping
    return shipping == null ? '待确认' : '¥' + shipping
  } },
  { title: '上货价', key: 'salePrice', width: 105, render: row => {
    const price = aiSkuById.value.get(row.skuId)?.salePrice
    return price == null ? '—' : '上货 ¥' + price
  } },
  { title: '操作', key: 'actions', width: 220, fixed: 'right', render: row => h(NSpace, { size: 8 }, { default: () => [
    h(NButton, { text: true, type: 'primary', disabled: !skuMatches(row).length, onClick: () => showAlternatives(row) },
      { default: () => '备选 ' + skuMatches(row).filter(match => !match.selected).length }),
    can('candidate.source') ? h(NButton, { text: true, type: 'primary', disabled: !offerOptions.value.length,
      onClick: () => openMatch(row) }, { default: () => '对应货源' }) : null,
    can('candidate.source') && aiSkuById.value.has(row.skuId) ? h(NButton, { text: true, type: 'primary',
      disabled: !!aiDraft.value?.stale, onClick: () => openPrice(row) }, { default: () => '上货价' }) : null,
    product.value?.captureVersion && aiSkuById.value.has(row.skuId) ? h(NButton, { text: true, type: 'primary',
      onClick: () => { pricingSku.value = row } }, { default: () => '定价' }) : null,
  ] }) },
])
const matchColumns = computed<DataTableColumns<SkuMatch>>(() => [
  { title: '商品 SKU', key: 'skuName', minWidth: 140, render: row => row.skuName || row.skuId },
  { title: '货源', key: 'offerId', minWidth: 120, render: row => {
    const offer = offerById.value.get(row.offerId), link = safeLink(offer?.url)
    return offer && link ? h('a', { href: link, target: '_blank', rel: 'noopener noreferrer' }, offer.title || platformLabel(offer.platform)) : '—'
  } },
  { title: '货源规格', key: 'sourceSpec', minWidth: 180,
    render: row => sourceSpecCell(row.sourceSpec, row.supplierSkuImageUrl) },
  { title: 'AI 评分', key: 'aiScore', width: 90, render: row => row.aiScore == null ? '—' : row.aiScore + ' 分' },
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
      <div v-if="pricingSku" class="panel pricing-overview"><strong>{{ product?.title || workspace.candidate.productId }}</strong></div>
      <div v-else class="overview panel">
        <NImage v-if="product?.imageUrl || workspace.candidate.imageUrl" :src="product?.imageUrl || workspace.candidate.imageUrl || ''" :width="56" :height="56" :img-props="imageRequestProps" :previewed-img-props="imageRequestProps" object-fit="cover" />
        <div><strong>{{ product?.title || workspace.candidate.productId }}</strong><div v-if="embedded" class="muted">商品 ID：{{ workspace.candidate.productId }}</div><div class="muted">{{ workspace.candidate.categoryPath.join(' / ') || '—' }}</div>
          <div v-if="can('collection.read')" class="muted">{{ workspace.candidate.collection ? (collectionLabels[workspace.candidate.collection.itemStatus || ''] || collectionLabels[workspace.candidate.collection.state] || workspace.candidate.collection.state) : '未提交采集' }}</div></div>
        <NSpace class="overview__actions">
          <NButton v-if="can('collection.submit') && capabilities.collector && !workspace.candidate.collection?.taskId" size="small" :loading="collecting" @click="collect">采集商品</NButton>
          <NButton v-if="can('collection.read') && workspace.candidate.collection?.taskId" size="small" @click="refreshCollection">刷新采集状态</NButton>
          <NButton v-if="can('collection.read')" size="small" :loading="productLoading" @click="refreshProduct()">刷新商品</NButton>
        </NSpace>
      </div>
      <section v-if="!pricingSku" class="panel offers-panel">
        <div class="panel-title"><strong>候选货源</strong><NButton v-if="can('candidate.source')" size="small" type="primary" @click="openOffer()">添加货源</NButton></div>
        <div class="offer-list">
          <div v-for="offer in workspace.offers" :key="offer.offerId" class="offer-card">
            <NImage v-if="offer.imageUrl" :src="offer.imageUrl" :width="42" :height="42" :img-props="imageRequestProps" :previewed-img-props="imageRequestProps" object-fit="cover" />
            <div class="offer-card__body">
              <a v-if="safeLink(offer.url)" class="offer-card__title" :title="offer.title || platformLabel(offer.platform) + '货源'" :href="safeLink(offer.url) || ''" target="_blank" rel="noopener noreferrer">{{ offer.title || platformLabel(offer.platform) + '货源' }}</a>
              <span v-else>链接无效</span>
              <div class="muted">{{ platformLabel(offer.platform) }} · {{ new Set(workspace.matches.filter(match => match.offerId === offer.offerId).map(match => match.skuId)).size }} 个 SKU</div>
            </div>
            <span v-if="offer.aiScore != null" class="offer-score">AI {{ offer.aiScore }} 分</span>
            <NSpace v-if="can('candidate.source')" class="offer-card__actions" size="small">
              <NButton text type="primary" @click="openOffer(offer)">编辑</NButton>
              <NPopconfirm @positive-click="removeOffer(offer)"><template #trigger><NButton text type="error">删除</NButton></template>删除该链接及其 SKU 对应关系？</NPopconfirm>
            </NSpace>
          </div>
          <span v-if="!workspace.offers.length" class="muted">暂无货源</span>
        </div>
        <div v-if="workspace.previousSource.reference" class="legacy muted">原有货源：<a v-if="safeLink(workspace.previousSource.reference)" :href="safeLink(workspace.previousSource.reference) || ''" target="_blank" rel="noopener noreferrer">{{ workspace.previousSource.reference }}</a><span v-else>{{ workspace.previousSource.reference }}</span>
          <NButton v-if="can('candidate.source') && safeLink(workspace.previousSource.reference)" text type="primary" @click="importPreviousSource">加入货源</NButton>
        </div>
      </section>
      <section class="panel list-panel sku-panel">
        <div class="panel-title"><strong>SKU 对应明细</strong><NSpace align="center"><a v-if="safeLink(aiDraft?.offerUrl)" :href="safeLink(aiDraft?.offerUrl) || ''" target="_blank" rel="noopener noreferrer">AI 货源</a><NTag v-if="aiDraft?.stale" size="small" type="warning">采集资料已变化</NTag><span class="muted">{{ product?.skus.length ?? 0 }} 项</span></NSpace></div>
        <div v-if="aiDraftError" class="muted">AI 匹配读取失败：{{ aiDraftError }}</div>
        <div v-if="productError" class="muted">{{ productError }}</div>
        <div v-else-if="productState === 'not_found'" class="muted">暂无采集商品</div>
        <NSplit v-else-if="pricingSku" direction="vertical" :default-size="0.3" :min="0.18" :max="0.7" style="flex: 1; min-height: 0">
          <template #1><DataTable :columns="skuColumns" :data="product?.skus ?? []" :loading="productLoading"
            :row-key="row => (row as Sku).skuId" :scroll-x="1120" viewport="fill" style="height: 100%" empty-description="暂无 SKU" /></template>
          <template #2><NScrollbar style="height: 100%" content-style="height: 100%"><PricePlanPanel :candidate-id="candidateId" :sku-id="pricingSku.skuId" :sku-name="pricingSku.name"
            :merchant-code="pricingSku.merchantCode || null" :writable="can('candidate.source')"
            :current-listing-price="aiSkuById.get(pricingSku.skuId)?.salePrice ?? null"
            :supplier-cost="selectedMatch(pricingSku)?.totalCost ?? null"
            @close="pricingSku = null" @saved="loadAiDraft()" /></NScrollbar></template>
        </NSplit>
        <DataTable v-else :columns="skuColumns" :data="product?.skus ?? []" :loading="productLoading" :row-key="row => (row as Sku).skuId" :scroll-x="1120" viewport="fill" empty-description="暂无 SKU" />
      </section>
      <div class="sourcing-footer">
        <span class="muted">{{ workspace.offers.length }} 个货源 · {{ product?.skus.length ?? 0 }} 个 SKU</span>
        <NButton v-if="can('candidate.source') && can('collection.read')" type="primary" :disabled="!aiDraft?.ready || !!aiDraft?.stale" @click="transferModal = true">确认并转入商品库</NButton>
      </div>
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
      <NFormItem label="货源 SKU 编码"><NInput v-model:value="matchForm.supplierSkuId" maxlength="200" /></NFormItem>
      <NFormItem label="AI 评分"><NInputNumber v-model:value="matchForm.aiScore" :min="0" :max="100" :precision="0" clearable /></NFormItem>
      <NFormItem label="匹配备注"><NInput v-model:value="matchForm.reason" maxlength="500" /></NFormItem>
      <NFormItem label="货源单价（元／份）"><NInput v-model:value="matchForm.unitPrice" placeholder="未知可留空" /></NFormItem>
      <NFormItem label="所需货源份数"><NInputNumber v-model:value="matchForm.quantity" :min="1" :max="100000" :precision="0" /></NFormItem>
      <NFormItem label="运费（元）"><NInput v-model:value="matchForm.shipping" placeholder="未知可留空" /></NFormItem>
      <template #action><NSpace><NButton @click="matchModal = false">取消</NButton><NButton type="primary" :loading="matchSaving" :disabled="!matchForm.sourceSpec.trim() || !matchOfferId" @click="saveMatch">保存</NButton></NSpace></template>
    </NModal>
    <NModal v-model:show="alternativesModal" preset="card" :title="'SKU 备选货源 · ' + (activeSku?.name || '')" class="alternatives-modal" :close-on-esc="false">
      <DataTable :columns="matchColumns" :data="alternatives" :scroll-x="1050" :row-key="row => (row as SkuMatch).matchId" viewport="fill" show-header-when-empty empty-description="暂无对应关系" />
    </NModal>
    <NModal v-model:show="priceModal" preset="dialog" title="修改上货价">
      <NFormItem :label="priceSku?.name || '商品 SKU'"><NInput v-model:value="priceValue" placeholder="上货价（元）" /></NFormItem>
      <template #action><NSpace><NButton @click="priceModal = false">取消</NButton><NButton type="primary" :loading="priceSaving" @click="savePrice">保存</NButton></NSpace></template>
    </NModal>
    <NModal v-model:show="transferModal" preset="dialog" title="转入商品库">
      <p>商品将转入商品库未分组。</p>
      <template #action><NSpace><NButton @click="transferModal = false">取消</NButton><NButton type="primary" :loading="transferring" @click="transferProduct">确认转入</NButton></NSpace></template>
    </NModal>
  </div>
</template>

<style scoped>
.sourcing-page { display: flex; height: 100%; min-height: 0; flex-direction: column; gap: var(--space-4); min-width: 0; }
.sourcing-page--embedded { flex: 1; padding: 0; }
.page-heading, .panel-title, .overview { display: flex; align-items: center; justify-content: space-between; gap: var(--space-3); }
.panel { background: var(--bg-surface); border: 1px solid var(--border-subtle); border-radius: var(--radius-card); padding: var(--space-4); min-width: 0; }
.list-panel { display: flex; min-height: 0; flex-direction: column; }
.sku-panel { flex: 1 1 auto; }
.overview { justify-content: flex-start; }
.overview__actions { margin-left: auto; }
.offers-panel { flex-shrink: 0; }
.offer-list { display: flex; gap: var(--space-3); overflow-x: auto; overflow-y: hidden; padding-bottom: var(--space-1); }
.offer-card { display: flex; flex: 0 0 350px; min-width: 0; max-width: 100%; align-items: center; gap: var(--space-3); padding: var(--space-3); border: 1px solid var(--border-subtle); border-radius: var(--radius-card); }
.offer-card__body { min-width: 0; flex: 1 1 0; }
.offer-card__title { display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow-wrap: anywhere; }
.offer-card__body > .muted { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.offer-score, .offer-card__actions { flex-shrink: 0; white-space: nowrap; }
.offer-score { color: var(--color-primary); }
.sourcing-footer { display: flex; align-items: center; justify-content: space-between; gap: var(--space-3); flex-shrink: 0; }
:global(.alternatives-modal) { display: flex; width: min(1100px, 94vw); height: min(540px, 82vh); flex-direction: column; }
:global(.alternatives-modal > .n-card-content) { display: flex; min-height: 0; flex: 1; flex-direction: column; }
.page-heading, .overview, .panel-title { flex-shrink: 0; }
.panel-title { margin-bottom: var(--space-3); }
.muted { color: var(--text-secondary); font-size: var(--font-size-secondary); }
.legacy { max-height: 68px; flex-shrink: 0; margin-top: var(--space-3); overflow: auto; overflow-wrap: anywhere; }
.error { color: var(--color-error, #d03050); }
:deep(.sku-cell) { display: flex; align-items: center; gap: var(--space-2); }
:deep(.sku-cell__body) { min-width: 0; }
:deep(.sku-cell__clamp) { display: -webkit-box; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow-wrap: anywhere; }
.pricing-overview { flex-shrink: 0; padding-block: var(--space-2); }
@media (max-width: 1000px) { .overview { flex-wrap: wrap; } }
@media (max-width: 700px) {
  .sourcing-page { height: auto; min-height: 100%; }
  .sku-panel { height: 480px; flex: none; }
}
</style>
