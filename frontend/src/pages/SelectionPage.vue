<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  NButton, NDatePicker, NImage, NInput, NModal, NPagination, NPopconfirm, NSelect, NSpace, NSwitch, NTag, NTooltip, useMessage,
} from 'naive-ui'
import type { DataTableColumns, DataTableRowKey } from 'naive-ui'

import { api, type Candidate, type CandidateProcessingStatus, type Capabilities, type CapturedProduct, type CollectionStatus, type Group, type SelectionItem, type SelectionRun, type SelectionShop, type Strategy } from '@/api'
import ContextSwitchBar from '@/shared/components/ContextSwitchBar.vue'
import DataTable from '@/shared/components/DataTable.vue'
import GroupManagerDialog from '@/shared/components/GroupManagerDialog.vue'
import { imageRequestProps, renderProductImage } from '@/shared/components/product-image'
import { activeCollectionStates, canRetryCollection, collectionLabel } from '@/features/collection/status'
import SourcingPage from '@/features/sourcing/SourcingPage.vue'
import StrategyDialog from './StrategyDialog.vue'

const message = useMessage()
const tabs = [{ key: 'candidates', label: '候选池' }, { key: 'strategies', label: '选品策略' }, { key: 'runs', label: '获取记录' }]
const activeTab = ref('candidates')
const groups = ref<Group[]>([])
const ledgerRules = ref<{value: string; label: string}[]>([])
const groupId = ref<string | null>(null)
const rankingDate = ref<string | null>(null)
const candidates = ref<Candidate[]>([])
const selectedKeys = ref<DataTableRowKey[]>([])
const incompleteOnly = ref(false)
const sourcingDialog = ref(false)
const sourcingCandidateId = ref<string | null>(null)
const total = ref(0)
const page = ref(1)
const pageSize = 20
const loading = ref(false)
const error = ref('')
const permissions = ref(new Set<string>())
const capabilities = ref<Capabilities>({ selectionExecution: false, centralSchedule: false, collector: false })
const strategies = ref<Strategy[]>([])
const strategyGroupId = ref<string | null>(null)
const visibleStrategies = computed(() => strategyGroupId.value ? strategies.value.filter(row => row.targetGroupId === strategyGroupId.value) : strategies.value)
const selectionShops = ref<SelectionShop[]>([])
const selectionShopsLoading = ref(false)
const selectionShopsError = ref('')
const updatingStrategies = ref(new Map<string, 'toggle' | 'delete'>())
const strategyLoading = ref(false)
const strategyError = ref('')
const runs = ref<SelectionRun[]>([])
const runsLoading = ref(false)
const runsError = ref('')
const detail = ref<SelectionRun | null>(null)
const detailDialog = ref(false)
const detailPage = ref(1)
const detailPageSize = 20
const detailLoading = ref(false)
const detailError = ref('')
let detailRequest = 0
const runningStrategies = ref(new Set<string>())
const pendingSubmissions = new Map<string, { key: string; version: number }>()
const removingCandidates = ref(false)
let candidateRequest = 0
let groupsRequest = 0
let groupsRefreshing = false
let groupsRefreshShowError = false
let disposed = false
let collectionPolling = false
let collectionCursor = 0
const collectionRefreshErrors = ref(new Set<string>())
let runTimer: number | undefined
let groupTimer: number | undefined

const groupOptions = computed(() => [
  { label: '全部分组', value: '' },
  ...groups.value.map(group => ({ label: group.name, value: group.groupId })),
])
const targetOptions = computed(() => groups.value.map(group => ({ label: group.name, value: group.groupId })))
const can = (permission: string) => permissions.value.has(permission)

function selectionFilters(row: Candidate) {
  const context = row.selectionContext
  if (!context) return '—'
  const brand = { all: '品牌不限', known: '知名品牌', unknown: '非知名品牌' }[context.brand] ?? '品牌未知'
  const price = context.priceMode === 'all' ? '价格不限'
    : context.priceAbove != null && context.priceBelow != null ? `¥${context.priceAbove}–¥${context.priceBelow}` : '价格未知'
  return `${brand} · ${price}`
}

function selectionDate(row: Candidate) {
  const context = row.selectionContext
  if (!context) return '—'
  const period = { realtime: '实时', '1d': '近1天', '7d': '近7天', '30d': '近30天' }[context.period] ?? '未知周期'
  const range = context.actualDateRange
  const begin = range?.beginDate?.slice(0, 10), end = range?.endDate?.slice(0, 10)
  const dates = begin && end ? begin === end ? begin : `${begin} 至 ${end}` : '日期未知'
  const label = `${period} · ${dates}`
  return context.source === 'historical_match' ? h(NTooltip, {}, {
    trigger: () => h('span', `${label} · 匹配`),
    default: () => '按商品和时间唯一匹配历史榜单，原始选品关联未记录',
  }) : label
}

function productLibraryUrl(value: string | null | undefined) {
  if (!value || !/^(?:\d{8,}|[a-z][a-z0-9_-]{1,63}:\d{8,})$/i.test(value)) return null
  return `https://pdc.mysiyuai.top/#/products?productId=${encodeURIComponent(value)}`
}

const nativeCollection = computed(() => can('collection.read') && capabilities.value.collectorNative)
const retryAllowed = computed(() => nativeCollection.value && can('collection.submit'))
const retrySelection = computed(() => candidates.value.filter(row =>
  selectedKeys.value.includes(row.candidateId) && canRetryCollection(row.collection)))

function collectionCell(row: Candidate) {
  if (!can('collection.read')) return null
  const collection = row.collection
  if (!collection) return '未提交'
  const state = collectionRefreshErrors.value.has(row.candidateId) ? '状态待更新' : collectionLabel(collection)
  const url = ['saved', 'exists'].includes(collection.itemStatus ?? '') ? productLibraryUrl(collection.productLibraryId) : null
  return h('div', { style: 'display:flex;align-items:center;gap:8px;white-space:nowrap' }, [
    h('span', state), collection.captureAvailable ? h(NButton, { text: true, type: 'primary',
      onClick: () => showCapture(row.candidateId) }, { default: () => '查看采集' }) : null,
    url ? h('a', { href: url, target: '_blank', rel: 'noopener noreferrer',
      style: 'white-space:nowrap' }, '查看商品') : null,
  ])
}

const processingLabels = {
  waiting_collection: ['待采集', 'default'],
  collection_queued: ['排队采集', 'default'],
  collecting: ['采集中', 'info'],
  collection_failed: ['采集异常', 'error'],
  collected: ['已采集', 'success'],
  waiting_sourcing: ['待找货源', 'default'],
  sourcing_queued: ['等货源任务', 'default'],
  sourcing: ['找货源中', 'info'],
  sourcing_failed: ['找货源异常', 'error'],
  ready_to_transfer: ['待转入', 'info'],
  transfer_pending: ['转入待确认', 'warning'],
  transferred: ['已转入', 'success'],
  rejected: ['不符合', 'warning'],
} as const satisfies Record<CandidateProcessingStatus, readonly [string, string]>

function processingCell(row: Candidate) {
  const state = row.processingStatus && processingLabels[row.processingStatus]
  if (!state) return '—'
  const tag = () => h(NTag, { size: 'small', bordered: false, type: state[1] }, { default: () => state[0] })
  const reason = (row.processingStatus === 'collection_failed' && row.collection?.message) || row.processingErrorCode
  return reason ? h(NTooltip, {}, { trigger: tag, default: () => reason }) : tag()
}

const columns: DataTableColumns<Candidate> = [
  { type: 'selection', disabled: row => !can('candidate.move') && !can('candidate.delete')
    && !(retryAllowed.value && canRetryCollection(row.collection)), width: 50 },
  { title: '商品 / 采集状态', key: 'productId', width: 250, render: row => h('div', {
    style: 'display:flex;align-items:center;gap:8px;white-space:nowrap',
  }, [
    renderProductImage(row.imageUrl), h('div', { style: 'display:flex;flex-direction:column;gap:2px' }, [
      row.captureTitle ? h('span', { title: row.captureTitle,
        style: 'max-width:170px;overflow:hidden;text-overflow:ellipsis' }, row.captureTitle) : null,
      h('span', row.productId), collectionCell(row),
    ]),
  ]) },
  { title: '类目', key: 'categoryPath', width: 190,
    render: row => row.categoryPath.length ? row.categoryPath.join(' / ') : '—' },
  { title: '筛选条件', key: 'selectionFilters', width: 160, render: row => selectionFilters(row) },
  { title: '榜单日期', key: 'selectionDate', width: 235, render: row => selectionDate(row) },
  { title: '处理状态', key: 'processingStatus', width: 118, render: processingCell },
  { title: '所属分组 / 货源', key: 'groupId', width: 140,
    render: row => `${groups.value.find(group => group.groupId === row.groupId)?.name ?? '—'} · ${
      row.sourcing?.selectedCount ? `已选${row.sourcing.selectedCount}项` : row.sourcing?.offerCount ? '匹配中'
        : row.sourceStatus === 'approved' ? '已确认（旧）' : row.sourceStatus === 'rejected' ? '不符合' : '未匹配'}` },
  { title: '操作', key: 'actions', width: 230, render: row => h(NSpace, { size: 8 }, { default: () => [
    can('candidate.read') ? h(NButton, { text: true, type: 'primary',
      onClick: () => { sourcingCandidateId.value = row.candidateId; sourcingDialog.value = true } },
      { default: () => '货源匹配' }) : null,
    (can('collection.submit') && capabilities.value.collector && !row.collection?.taskId)
      || (retryAllowed.value && canRetryCollection(row.collection))
      ? h(NButton, { text: true, type: 'primary', loading: collectingIds.value.has(row.candidateId),
          onClick: () => collectCandidate(row) }, { default: () => row.collection?.taskId ? '重新采集' : '提交采集' }) : null,
    can('collection.read') && row.collection ? h(NButton, { text: true, type: 'primary', onClick: () => showCollection(row) },
      { default: () => '采集状态' }) : null,
    can('candidate.delete') ? h(NPopconfirm, { positiveText: '确认', negativeText: '取消',
      onPositiveClick: () => removeCandidates([row.candidateId]) }, {
      trigger: () => h(NButton, { text: true, type: 'error', disabled: removingCandidates.value }, { default: () => '删除' }),
      default: () => '删除候选商品及其运营中心采集资料、货源对应关系？',
    }) : null,
  ] }) },
]

const strategyColumns = computed<DataTableColumns<Strategy>>(() => [
  { title: '策略名称', key: 'name', minWidth: 220 },
  { title: '目标分组', key: 'targetGroupId', width: 140, render: row => groups.value.find(group => group.groupId === row.targetGroupId)?.name ?? '待采集' },
  { title: '自动入池', key: 'autoWriteback', width: 100, render: row => row.autoWriteback ? (capabilities.value.selectionAutoWriteback ? '开启' : '待启用') : '关闭' },
  { title: '店铺', key: 'platformShopId', minWidth: 160,
    render: row => {
      const id = row.conditions.platformShopId
      if (typeof id !== 'string' || !id) return '未指定'
      return selectionShops.value.find(shop => shop.platformShopId === id)?.shopName || id
    } },
  { title: '状态', key: 'enabled', width: 120,
    render: row => h(NTag, { type: row.enabled ? 'success' : 'default', size: 'small', bordered: false },
      { default: () => row.enabled ? '启用' : '停用' }) },
  { title: '操作', key: 'actions', width: 350, render: row => h(NSpace, { size: 14 }, {
    default: () => [
      can('strategy.write') ? h(NButton, { text: true, type: 'primary', onClick: () => openStrategy(row) },
        { default: () => '编辑' }) : null,
      can('strategy.write') ? h(NButton, { text: true, type: 'primary',
        loading: updatingStrategies.value.get(row.strategyId) === 'toggle',
        disabled: updatingStrategies.value.get(row.strategyId) === 'delete', onClick: () => toggleStrategy(row) },
        { default: () => row.enabled ? '停用' : '启用' }) : null,
      can('strategy.write') ? h(NPopconfirm, { positiveText: '确认删除', negativeText: '取消',
        onPositiveClick: () => removeStrategy(row) }, {
        trigger: () => h(NButton, { text: true, type: 'error',
          loading: updatingStrategies.value.get(row.strategyId) === 'delete',
          disabled: updatingStrategies.value.has(row.strategyId) }, { default: () => '删除' }),
        default: () => `删除「${row.name}」？后续定时停止，已有运行和选品结果保留。`,
      }) : null,
      can('strategy.schedule') && capabilities.value.centralSchedule
        ? h(NButton, { text: true, type: 'primary', onClick: () => openSchedule(row) }, { default: () => '定时' }) : null,
      can('selection.run') ? h(NTooltip, {}, {
        trigger: () => h('span', [
          h(NButton, { text: true, type: 'primary', loading: runningStrategies.value.has(row.strategyId),
            disabled: !capabilities.value.selectionExecution || !row.enabled || !row.conditions.platformShopId,
            onClick: () => runStrategy(row) }, { default: () => '立即获取' }),
        ]),
        default: () => !row.enabled ? '策略已停用' : !row.conditions.platformShopId ? '请先编辑策略选择店铺' : capabilities.value.selectionExecution ? '立即获取' : 'Worker 选品尚未接入',
      }) : null,
    ],
  }) },
])

const runStates: Record<string, string> = { queued: '等待中', running: '进行中', succeeded: '已完成', partial: '部分完成', failed: '失败' }
const errorLabels: Record<string, string> = { NO_AVAILABLE_WORKER: '没有可用店铺', WAITING_FOR_WORKER: '等待设备',
  SHOP_SESSION_EXPIRED: '店铺登录已失效', RPA_SESSION_UNAVAILABLE: '店铺会话不可用',
  PLATFORM_BUSINESS_REJECTED: '平台拒绝请求', PLATFORM_RESPONSE_INVALID: '平台返回异常',
  PLATFORM_REQUEST_FAILED: '平台连接失败', CATEGORY_PATH_UNCONFIRMED: '店铺类目不匹配',
  CENTER_UNAVAILABLE: '中控连接不可用', CENTER_ACCESS_DENIED: '中控授权无效', SELECTED_SHOP_UNAVAILABLE: '所选店铺当前不可用',
  CATEGORY_CACHE_MISSING: '请先获取所选店铺类目' }
const runColumns: DataTableColumns<SelectionRun> = [
  { title: '策略名称', key: 'strategyName', minWidth: 200 },
  { title: '发起时间', key: 'createdAt', minWidth: 180, render: row => new Date(row.createdAt * 1000).toLocaleString('zh-CN') },
  { title: '状态', key: 'state', width: 120, render: row => runStates[row.state] ?? row.state },
  { title: '自动入池', key: 'writebackState', width: 150, render: row => row.writebackState === 'completed' ? `已入 ${row.written ?? 0}`
    : row.writebackState === 'partial' ? '部分失败' : row.writebackState === 'failed' ? '未完成'
      : row.writebackState === 'pending' || row.writebackState === 'running' ? '处理中' : '未开启' },
  { title: '原因', key: 'errorCode', minWidth: 160, render: row => row.errorCode ? errorLabels[row.errorCode] ?? row.errorCode : '—' },
  { title: '操作', key: 'action', width: 100, render: row => h(NButton, { text: true, type: 'primary',
    onClick: () => openRun(row.runId) }, { default: () => '查看' }) },
]
const itemColumns: DataTableColumns<SelectionItem> = [
  { title: '图片', key: 'image', width: 76, render: row => renderProductImage(row.rankData?.product_info?.image_url) },
  { title: '排名', key: 'rank', width: 80 },
  { title: '商品 ID', key: 'productId', minWidth: 190 },
  { title: '类目', key: 'categoryPath', minWidth: 220, render: row => row.categoryPath?.join(' / ') || '—' },
]

async function loadGroups() {
  const current = ++groupsRequest
  const result = await api.groups()
  if (current !== groupsRequest) return
  groups.value = result.groups
  ledgerRules.value = result.ledgerRules ?? []
  if (groupId.value && !result.groups.some(group => group.groupId === groupId.value)) {
    groupId.value = null
    selectedKeys.value = []
    if (page.value !== 1) page.value = 1
    else await loadCandidates()
  }
  if (strategyGroupId.value && !result.groups.some(group => group.groupId === strategyGroupId.value)) strategyGroupId.value = null
}

async function refreshGroups(showFailure = false) {
  if (!can('group.read')) return
  if (showFailure) groupsRefreshShowError = true
  if (groupsRefreshing) return
  groupsRefreshing = true
  try { await loadGroups() }
  catch (failure) {
    if (groupsRefreshShowError && !disposed) message.error(failure instanceof Error ? failure.message : '分组刷新失败')
  } finally {
    groupsRefreshing = false
    groupsRefreshShowError = false
  }
}

function refreshGroupOptions(visible: boolean) {
  if (visible) void refreshGroups(true)
}

async function loadCandidates(silent = false) {
  const current = ++candidateRequest
  if (!silent) loading.value = true
  error.value = ''
  try {
    const result = await api.candidates(groupId.value, (page.value - 1) * pageSize, pageSize, rankingDate.value,
      ...(incompleteOnly.value ? [true] : []))
    if (current !== candidateRequest) return
    if (page.value > 1 && result.items.length === 0) {
      page.value = Math.max(1, Math.ceil(result.total / pageSize))
      return
    }
    candidates.value = result.items
    selectedKeys.value = selectedKeys.value.filter(id => result.items.some(row => row.candidateId === id))
    const activeIds = new Set(result.items.filter(row => row.collection?.taskId
      && activeCollectionStates.has(row.collection.state)).map(row => row.candidateId))
    collectionRefreshErrors.value = new Set([...collectionRefreshErrors.value].filter(id => activeIds.has(id)))
    total.value = result.total
  } catch (failure) {
    if (current === candidateRequest) error.value = failure instanceof Error ? failure.message : '加载失败'
  } finally {
    if (current === candidateRequest) loading.value = false
  }
}

async function loadStrategies() {
  strategyLoading.value = true
  strategyError.value = ''
  try { strategies.value = (await api.strategies()).items }
  catch (failure) { strategyError.value = failure instanceof Error ? failure.message : '加载失败' }
  finally { strategyLoading.value = false }
}

async function loadSelectionShops() {
  if (!capabilities.value.selectionExecution || !can('selection.run') || selectionShopsLoading.value) return
  selectionShopsLoading.value = true
  selectionShopsError.value = ''
  try { selectionShops.value = (await api.selectionShops()).shops }
  catch (failure) { selectionShopsError.value = failure instanceof Error ? failure.message : '店铺清单不可用' }
  finally { selectionShopsLoading.value = false }
}

async function toggleStrategy(strategy: Strategy) {
  if (updatingStrategies.value.has(strategy.strategyId)) return
  updatingStrategies.value.set(strategy.strategyId, 'toggle')
  try {
    const updated = await api.updateStrategy(strategy, strategy.name, strategy.conditions, !strategy.enabled)
    strategies.value = strategies.value.map(item => item.strategyId === strategy.strategyId ? updated : item)
    message.success(updated.enabled ? '已启用' : '已停用')
  } catch (failure) {
    message.error(failure instanceof Error ? failure.message : '操作失败')
  } finally {
    updatingStrategies.value.delete(strategy.strategyId)
  }
}

async function removeStrategy(strategy: Strategy) {
  const id = strategy.strategyId
  if (updatingStrategies.value.has(id)) return false
  updatingStrategies.value.set(id, 'delete')
  try {
    await api.deleteStrategy(id)
    strategies.value = strategies.value.filter(item => item.strategyId !== id)
    pendingSubmissions.delete(id)
    message.success('已删除策略')
  } catch (failure) {
    message.error(failure instanceof Error ? failure.message : '删除失败')
    return false
  } finally {
    updatingStrategies.value.delete(id)
  }
}

async function loadRuns() {
  runsLoading.value = true
  runsError.value = ''
  try { runs.value = (await api.selectionRuns()).items }
  catch (failure) { runsError.value = failure instanceof Error ? failure.message : '加载失败' }
  finally { runsLoading.value = false }
}

async function openRun(id: string) {
  const current = ++detailRequest
  detailPage.value = 1
  try {
    const result = await api.selectionRun(id, 0, detailPageSize)
    if (current !== detailRequest) return
    detailError.value = ''
    detail.value = result
    detailDialog.value = true
  }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '加载失败') }
}

async function retryWriteback() {
  if (!detail.value) return
  try { await api.retryWriteback(detail.value.runId); await refreshRunDetail(detail.value.runId); message.success('已重试') }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '重试失败') }
}

let detailPolling = false
async function changeDetailPage(pageNumber: number) {
  if (!detail.value || detailLoading.value) return
  const id = detail.value.runId
  const current = ++detailRequest
  detailPage.value = pageNumber
  detailError.value = ''
  detailLoading.value = true
  detail.value = { ...detail.value, items: [] }
  try {
    const result = await api.selectionRun(id, (pageNumber - 1) * detailPageSize, detailPageSize)
    if (current === detailRequest && detailDialog.value) detail.value = result
  } catch (failure) {
    if (current === detailRequest) detailError.value = failure instanceof Error ? failure.message : '加载失败'
  } finally { if (current === detailRequest) detailLoading.value = false }
}

async function refreshRunDetail(id: string) {
  if (detailPolling || detailLoading.value) return
  detailPolling = true
  const current = detailRequest
  try {
    const result = await api.selectionRun(id, (detailPage.value - 1) * detailPageSize, detailPageSize)
    if (current === detailRequest && detailDialog.value && detail.value?.runId === id) detail.value = result
  } catch { /* The next refresh will retry without clearing the displayed rows. */ }
  finally { detailPolling = false }
}

function selectGroup(value: string) {
  groupId.value = value || null
  selectedKeys.value = []
  page.value = 1
  void loadCandidates()
}

function filterIncomplete(value: boolean) {
  incompleteOnly.value = value
  selectedKeys.value = []
  if (page.value === 1) void loadCandidates()
  else page.value = 1
}

function selectCandidateDate(value: string | [string, string] | null) {
  const next = typeof value === 'string' ? value : null
  if (next === rankingDate.value) return
  rankingDate.value = next
  selectedKeys.value = []
  page.value = 1
  void loadCandidates()
}

const groupDialog = ref(false)
function openGroupManager() { groupDialog.value = true; void refreshGroups(true) }
async function createGroup(name: string, rule?: string) {
  if (rule) await api.createGroup(name, rule)
  else await api.createGroup(name)
  await loadGroups()
}
async function renameGroup(id: string, name: string) { await api.renameGroup(id, name); await loadGroups() }
async function deleteGroup(id: string) {
  await api.deleteGroup(id)
  if (groupId.value === id) { groupId.value = null; page.value = 1; selectedKeys.value = [] }
  await Promise.all([loadGroups(), loadCandidates()])
}

async function removeCandidates(ids: string[]) {
  if (!ids.length || removingCandidates.value) return
  removingCandidates.value = true
  try {
    const results = await Promise.allSettled(ids.map(id => api.deleteCandidate(id)))
    const removed = new Set(ids.filter((_id, index) => results[index]?.status === 'fulfilled'))
    selectedKeys.value = selectedKeys.value.filter(key => !removed.has(String(key)))
    try { await Promise.all([loadGroups(), loadCandidates()]) }
    catch { message.error('数据刷新失败') }
    const failure = results.find(result => result.status === 'rejected')
    if (failure?.status === 'rejected') {
      const reason = failure.reason instanceof Error ? failure.reason.message : '请重试'
      message.error(`已删除 ${removed.size} 条，${ids.length - removed.size} 条未删除：${reason}`)
    } else message.success('已删除')
  } finally { removingCandidates.value = false }
}

const moveDialog = ref(false)
const targetGroup = ref<string | null>(null)
const moving = ref(false)
async function moveSelected() {
  if (!targetGroup.value || !selectedKeys.value.length || moving.value) return false
  moving.value = true
  const target = targetGroup.value
  const keys = selectedKeys.value.map(String)
  const results = await Promise.allSettled(keys.map(key => api.moveCandidate(key, target)))
  const failures = results.filter(result => result.status === 'rejected')
  selectedKeys.value = keys.filter((_key, index) => results[index]?.status === 'rejected')
  try { await Promise.all([loadGroups(), loadCandidates()]) }
  catch { message.error('数据刷新失败') }
  moving.value = false
  if (failures.length) {
    const failure = failures[0]
    const reason = failure?.status === 'rejected' && failure.reason instanceof Error
      ? failure.reason.message : '请重试'
    message.error(`已移动 ${keys.length - failures.length} 条，${failures.length} 条未移动：${reason}`)
  } else message.success('已移动')
  return failures.length === 0
}
async function submitMove() {
  if (await moveSelected()) moveDialog.value = false
}

const collectingIds = ref(new Set<string>())
const collectionDialog = ref(false)
const collectionResult = ref<CollectionStatus | null>(null)
const captureDialog = ref(false)
const captureProduct = ref<CapturedProduct | null>(null)
async function showCapture(candidateId: string) {
  try { captureProduct.value = (await api.collectionCapture(candidateId)).product; captureDialog.value = true }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '读取采集资料失败') }
}
function updateSourcingCandidate(candidate: Candidate) {
  const index = candidates.value.findIndex(row => row.candidateId === candidate.candidateId)
  if (index >= 0) candidates.value[index] = candidate
}
async function requestCollection(candidate: Candidate, retry: boolean) {
  const id = candidate.candidateId
  collectingIds.value.add(id)
  try {
    candidate.collection = retry ? await api.submitCollection(id, true) : await api.submitCollection(id)
    return candidate.collection
  } finally { collectingIds.value.delete(id) }
}

async function collectCandidate(candidate: Candidate) {
  if (collectingIds.value.has(candidate.candidateId)) return
  try {
    collectionResult.value = await requestCollection(candidate, canRetryCollection(candidate.collection))
    collectionDialog.value = true
    if (candidate.processingStatus) await loadCandidates(true)
  }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '提交失败') }
}

async function retrySelected() {
  if (!retryAllowed.value || collectingIds.value.size) return
  const rows = retrySelection.value
  if (!rows.length) return
  const results = await Promise.allSettled(rows.map(row => requestCollection(row, true)))
  const failed = results.filter(result => result.status === 'rejected')
  const submitted = new Set(rows.filter((_, i) => results[i]?.status === 'fulfilled').map(row => row.candidateId))
  selectedKeys.value = selectedKeys.value.filter(id => !submitted.has(String(id)))
  if (failed.length) message.error(`已提交 ${submitted.size} 件，${failed.length} 件未提交。原因：${failed[0]?.reason?.message ?? '请刷新核对'}`)
  else message.success(`已提交 ${submitted.size} 件重采`)
  await loadCandidates(true)
}
async function showCollection(candidate: Candidate) {
  try {
    collectionResult.value = await api.collectionStatus(candidate.candidateId)
    candidate.collection = collectionResult.value
    const errors = new Set(collectionRefreshErrors.value)
    errors.delete(candidate.candidateId)
    collectionRefreshErrors.value = errors
    collectionDialog.value = true
    if (candidate.processingStatus) await loadCandidates(true)
  }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '加载失败') }
}

async function refreshCandidateCollections() {
  if (collectionPolling || !can('collection.read') || !capabilities.value.collector) return
  const active = candidates.value.filter(candidate => candidate.collection?.taskId
    && activeCollectionStates.has(candidate.collection.state))
  if (!active.length) return
  const start = collectionCursor % active.length
  const batch = Array.from({ length: Math.min(active.length, 5) }, (_, index) => {
    const candidate = active[(start + index) % active.length]!
    return { candidateId: candidate.candidateId, taskId: candidate.collection!.taskId }
  })
  collectionCursor = (start + batch.length) % active.length
  const request = candidateRequest
  collectionPolling = true
  try {
    const results = await Promise.allSettled(batch.map(candidate => api.collectionStatus(candidate.candidateId)))
    if (request !== candidateRequest) return
    const errors = new Set(collectionRefreshErrors.value)
    let phaseChanged = false
    results.forEach((result, index) => {
      const candidate = batch[index]!
      const current = candidates.value.find(row => row.candidateId === candidate.candidateId)
      if (!current || current.collection?.taskId !== candidate.taskId) return
      if (result.status === 'fulfilled') {
        const old = current.collection
        if ((old.updatedAt ?? 0) > (result.value.updatedAt ?? 0)
            || (old.state === 'completed' && result.value.state !== 'completed')) return
        if (current.processingStatus && (old.state !== result.value.state || old.itemStatus !== result.value.itemStatus)) phaseChanged = true
        current.collection = result.value
        errors.delete(candidate.candidateId)
      }
      else errors.add(candidate.candidateId)
    })
    collectionRefreshErrors.value = errors
    if (phaseChanged) await loadCandidates(true)
  } finally { collectionPolling = false }
}

const strategyDialog = ref(false)
const editingStrategy = ref<Strategy | null>(null)
const scheduleDialog = ref(false)
const scheduleStrategy = ref<Strategy | null>(null)
const scheduleEnabled = ref(false)
const scheduleKind = ref<'daily' | 'hourly'>('daily')
const scheduleTime = ref('09:00')
const scheduleInterval = ref(1)
const scheduleSaving = ref(false)
const scheduleKinds = [{ label: '每天', value: 'daily' }, { label: '按小时', value: 'hourly' }]
const scheduleIntervals = [1, 2, 3, 4, 6, 8, 12, 24].map(value => ({ label: `${value} 小时`, value }))
async function openSchedule(strategy: Strategy) {
  try {
    const { schedule } = await api.strategySchedule(strategy.strategyId)
    scheduleStrategy.value = strategy
    scheduleEnabled.value = schedule?.enabled ?? false
    scheduleKind.value = schedule?.kind ?? 'daily'
    scheduleTime.value = schedule?.local_time ?? '09:00'
    scheduleInterval.value = schedule?.interval_hours ?? 1
    scheduleDialog.value = true
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '加载失败') }
}
async function saveSchedule() {
  if (!scheduleStrategy.value || scheduleSaving.value) return
  if (scheduleKind.value === 'daily' && !/^([01]\d|2[0-3]):[0-5]\d$/.test(scheduleTime.value)) {
    message.error('请输入有效时间'); return
  }
  scheduleSaving.value = true
  try {
    await api.saveStrategySchedule(scheduleStrategy.value.strategyId, {
      enabled: scheduleEnabled.value, kind: scheduleKind.value,
      local_time: scheduleKind.value === 'daily' ? scheduleTime.value : null,
      interval_hours: scheduleKind.value === 'hourly' ? scheduleInterval.value : null,
    })
    scheduleDialog.value = false
    message.success('已保存')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '保存失败') }
  finally { scheduleSaving.value = false }
}
function openStrategy(strategy: Strategy | null) {
  editingStrategy.value = strategy
  void loadSelectionShops()
  void refreshGroups()
  strategyDialog.value = true
}
async function runStrategy(strategy: Strategy) {
  if (runningStrategies.value.has(strategy.strategyId)) return
  runningStrategies.value = new Set(runningStrategies.value).add(strategy.strategyId)
  let submission = pendingSubmissions.get(strategy.strategyId)
  if (!submission || submission.version !== strategy.version) {
    submission = { key: crypto.randomUUID(), version: strategy.version }
    pendingSubmissions.set(strategy.strategyId, submission)
  }
  try {
    await api.runStrategy(strategy, submission.key)
    pendingSubmissions.delete(strategy.strategyId)
    message.success('已发起')
  }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '发起失败') }
  finally {
    const next = new Set(runningStrategies.value)
    next.delete(strategy.strategyId)
    runningStrategies.value = next
  }
}

watch(page, () => { selectedKeys.value = []; void loadCandidates() })
watch(detailDialog, visible => {
  if (!visible) { detailRequest++; detailLoading.value = false }
})
watch(activeTab, tab => { if (tab === 'candidates' && can('candidate.read')) void loadCandidates() })
watch([activeTab, permissions], ([tab]) => {
  if (tab === 'strategies' && can('strategy.read')) { void loadStrategies(); void loadSelectionShops() }
  if (tab === 'runs' && can('selection.read')) void loadRuns()
})
onMounted(async () => {
  try {
    const info = await api.permissions() as { items: { id: string; canGrant: boolean }[] }
    permissions.value = new Set(info.items.filter(item => item.canGrant).map(item => item.id))
    await Promise.all([loadGroups(), loadCandidates(), api.capabilities().then(value => { capabilities.value = value })])
  } catch (failure) { error.value = failure instanceof Error ? failure.message : '加载失败' }
  if (disposed) return
  runTimer = window.setInterval(() => {
    if (activeTab.value === 'candidates') void refreshCandidateCollections()
    if (activeTab.value === 'runs' && can('selection.read') && !runsLoading.value
        && runs.value.some(run => run.state === 'queued' || run.state === 'running' || run.writebackState === 'pending' || run.writebackState === 'running')) void loadRuns()
    if (detailDialog.value && detail.value && (detail.value.state === 'queued' || detail.value.state === 'running'
        || detail.value.writebackState === 'pending' || detail.value.writebackState === 'running')) void refreshRunDetail(detail.value.runId)
  }, 5000)
  groupTimer = window.setInterval(() => {
    if (document.visibilityState !== 'hidden') void refreshGroups()
  }, 30000)
})
onBeforeUnmount(() => {
  disposed = true
  groupsRequest++
  if (runTimer) window.clearInterval(runTimer)
  if (groupTimer) window.clearInterval(groupTimer)
})
</script>

<template>
  <div class="page-container selection-page">
    <ContextSwitchBar class="selection-tabs" label="选品切换" appearance="framed" :items="tabs" :active-key="activeTab" @select="activeTab = $event" />
    <template v-if="activeTab === 'candidates'">
      <section class="toolbar">
        <NSpace align="center">
          <NSelect :value="groupId ?? ''" :options="groupOptions" class="group-select"
            @update:value="selectGroup" @update:show="refreshGroupOptions" />
          <span>榜单日期</span>
          <NDatePicker :formatted-value="rankingDate" value-format="yyyy-MM-dd" type="date" clearable
            placeholder="全部日期" class="date-select" @update:formatted-value="selectCandidateDate" />
          <NSpace v-if="nativeCollection" align="center" :size="6">
            <NSwitch :value="incompleteOnly" aria-label="仅缺标题或主图" @update:value="filterIncomplete" />
            <span>仅缺标题或主图</span>
          </NSpace>
        </NSpace>
        <NSpace>
          <NButton v-if="can('group.read')" @click="openGroupManager">分组管理</NButton>
          <NPopconfirm v-if="retryAllowed && retrySelection.length" positive-text="确认重采" negative-text="取消"
            @positive-click="retrySelected">
            <template #trigger><NButton type="primary" :disabled="!!collectingIds.size">重采所选（{{ retrySelection.length }}）</NButton></template>
            重采本页选中的 {{ retrySelection.length }} 件可重试商品？已有采集资料只补缺失的标题和主图。
          </NPopconfirm>
          <NButton v-if="can('candidate.move')" :disabled="!selectedKeys.length"
            @click="targetGroup = null; moveDialog = true">移动分组</NButton>
          <NPopconfirm v-if="can('candidate.delete')" positive-text="确认" negative-text="取消"
            @positive-click="removeCandidates(selectedKeys.map(String))">
            <template #trigger><NButton :disabled="!selectedKeys.length || removingCandidates" type="error">删除</NButton></template>
            删除选中的候选商品及其运营中心采集资料、货源对应关系？
          </NPopconfirm>
        </NSpace>
      </section>
      <section class="results">
        <DataTable :columns="columns" :data="candidates" :loading="loading" :error="error" :scroll-x="1373"
          :row-key="row => (row as Candidate).candidateId" :checked-row-keys="selectedKeys"
          viewport="fill" show-header-when-empty empty-description="暂无候选商品"
          @update:checked-row-keys="selectedKeys = $event" @retry="loadCandidates" />
        <div class="pagination">
          <span>共 {{ total }} 条</span>
          <NPagination v-model:page="page" :page-size="pageSize" :item-count="total" />
        </div>
      </section>
    </template>
    <section v-else-if="activeTab === 'strategies'" class="results">
      <div class="result-actions"><NSelect v-model:value="strategyGroupId" clearable :options="targetOptions" placeholder="全部分组" style="width: 180px" @update:show="refreshGroupOptions" /><NButton v-if="can('strategy.write')" type="primary" @click="openStrategy(null)">新建策略</NButton></div>
      <DataTable :columns="strategyColumns" :data="visibleStrategies" :loading="strategyLoading" :error="strategyError"
        viewport="fill" show-header-when-empty empty-description="暂无选品策略" @retry="loadStrategies" />
    </section>
    <section v-else class="results">
      <DataTable :columns="runColumns" :data="runs" :loading="runsLoading" :error="runsError"
        viewport="fill" show-header-when-empty empty-description="暂无获取记录" @retry="loadRuns" />
    </section>

    <NModal v-model:show="sourcingDialog" preset="card" title="货源匹配" class="sourcing-modal" :close-on-esc="false">
      <SourcingPage v-if="sourcingDialog && sourcingCandidateId" :candidate-id="sourcingCandidateId" embedded
        :initial-permissions="[...permissions]" :initial-capabilities="capabilities" @candidate-update="updateSourcingCandidate" />
    </NModal>
    <GroupManagerDialog v-model:show="groupDialog" :ledger-rules="ledgerRules" :groups="groups" :can-create="can('group.create')"
      :can-rename="can('group.update')" :can-delete="can('group.delete')"
      :create="createGroup" :rename="renameGroup" :remove="deleteGroup" />
    <NModal v-model:show="moveDialog" preset="dialog" title="移动分组">
      <NSelect v-model:value="targetGroup" :options="targetOptions" placeholder="选择分组" @update:show="refreshGroupOptions" />
      <template #action>
        <NSpace><NButton @click="moveDialog = false">取消</NButton>
          <NButton type="primary" :loading="moving" @click="submitMove">确定</NButton></NSpace>
      </template>
    </NModal>
    <NModal v-model:show="collectionDialog" preset="dialog" title="采集状态">
      <p>{{ collectionLabel(collectionResult) }}</p>
      <p v-if="collectionResult?.browserName">采集窗口：{{ collectionResult.browserName }}</p>
      <p v-if="collectionResult?.message">{{ collectionResult.message }}</p>
      <p v-if="collectionResult?.productLibraryId">商品库 ID：{{ collectionResult.productLibraryId }}</p>
      <template #action><NButton @click="collectionDialog = false">关闭</NButton></template>
    </NModal>
    <NModal v-model:show="captureDialog" preset="card" title="采集资料" style="width:min(900px,95vw);max-height:90vh;overflow:auto">
      <template v-if="captureProduct">
        <p>{{ captureProduct.title || captureProduct.productId }}</p>
        <p>商品主图（{{ captureProduct.mainImages.length }}）</p>
        <NSpace><NImage v-for="url in captureProduct.mainImages" :key="url" :src="url" :width="64" :height="64" :img-props="{ ...imageRequestProps, loading: 'lazy' }" :previewed-img-props="imageRequestProps" object-fit="cover" /></NSpace>
        <p>商品详情图（{{ captureProduct.detailImages.length }}）</p>
        <NSpace><NImage v-for="url in captureProduct.detailImages" :key="url" :src="url" :width="64" :height="64" :img-props="{ ...imageRequestProps, loading: 'lazy' }" :previewed-img-props="imageRequestProps" object-fit="cover" /></NSpace>
        <p>SKU（{{ captureProduct.skus.length }}）</p>
        <div v-for="(sku, index) in captureProduct.skus" :key="sku.skuId || index" style="display:flex;align-items:center;gap:12px;margin:8px 0">
          <NImage v-if="sku.image" :src="sku.image" :width="56" :height="56" :img-props="{ ...imageRequestProps, loading: 'lazy' }" :previewed-img-props="imageRequestProps" object-fit="cover" />
          <span v-else style="width:56px;color:#999">无图片</span>
          <span>{{ sku.specs.map(spec => `${spec.name || '规格'}：${spec.value || '未取得'}`).join(' / ') || '规格未取得' }}</span>
          <span style="color:#888">¥{{ sku.price }} · 库存 {{ sku.stock }}（预设）</span>
        </div>
      </template>
    </NModal>
    <NModal v-model:show="scheduleDialog" preset="dialog" title="选品定时">
      <NSpace vertical :size="16">
        <NSpace align="center"><span>启用</span><NSwitch v-model:value="scheduleEnabled" /></NSpace>
        <NSelect v-model:value="scheduleKind" :options="scheduleKinds" />
        <NInput v-if="scheduleKind === 'daily'" v-model:value="scheduleTime" placeholder="09:00" maxlength="5" />
        <NSelect v-else v-model:value="scheduleInterval" :options="scheduleIntervals" />
      </NSpace>
      <template #action><NSpace><NButton @click="scheduleDialog = false">取消</NButton>
        <NButton type="primary" :loading="scheduleSaving" @click="saveSchedule">保存</NButton></NSpace></template>
    </NModal>
    <NModal v-model:show="detailDialog" preset="card" title="获取结果" class="detail-modal">
      <NSpace v-if="detail?.writebackState && detail.writebackState !== 'disabled'" align="center">
        <span>入池 {{ detail.written ?? 0 }} · 已存在 {{ detail.dup ?? 0 }} · 终局跳过 {{ detail.skippedTerminal ?? 0 }} · 失败 {{ detail.failed ?? 0 }}</span>
        <NButton v-if="detail.writebackState === 'partial' && can('selection.run') && can('candidate.write')" text type="primary" @click="retryWriteback">重试入池</NButton>
      </NSpace>
      <div v-if="detail?.actualDateRange" class="detail-period">
        数据日期：{{ detail.actualDateRange.beginDate.slice(0, 10) }} 至 {{ detail.actualDateRange.endDate.slice(0, 10) }}
      </div>
      <div v-if="detail?.errorCode" class="detail-error">{{ errorLabels[detail.errorCode] ?? detail.errorCode }}</div>
      <div v-for="item in detail?.state === 'succeeded' ? [] : detail?.errorDetails ?? []" :key="`${item.operation}-${item.code}-${item.platformCode}`" class="detail-error">
        {{ item.code ? errorLabels[item.code] ?? item.code : '获取失败' }}<template v-if="item.platformCode !== null">（{{ item.platformCode }}）</template>
      </div>
      <div class="detail-table">
        <DataTable :columns="itemColumns" :data="detail?.items ?? []" :row-key="row => row.productId" :loading="detailLoading"
          :scroll-x="600" viewport="fill" show-header-when-empty empty-description="暂无商品" />
      </div>
      <div v-if="detailError" class="detail-error">{{ detailError }} <NButton text @click="changeDetailPage(detailPage)">重试</NButton></div>
      <div class="pagination">
        <span>共 {{ detail?.itemsTotal ?? detail?.items?.length ?? 0 }} 条</span>
        <NPagination :page="detailPage" :page-size="detailPageSize" :item-count="detail?.itemsTotal ?? detail?.items?.length ?? 0"
          :disabled="detailLoading" @update:page="changeDetailPage" />
      </div>
    </NModal>
    <StrategyDialog v-model:show="strategyDialog" :strategy="editingStrategy"
      :can-load="capabilities.selectionExecution && can('selection.run')" :shops="selectionShops" :groups="groups"
      :shops-loading="selectionShopsLoading" :shops-error="selectionShopsError"
      @reload-shops="loadSelectionShops" @saved="loadStrategies" />
  </div>
</template>

<style scoped>
.selection-page { height: 100%; min-height: 0; }
.selection-tabs, .toolbar { flex: 0 0 auto; }
:global(.sourcing-modal) { display: flex; width: min(1500px, 96vw); height: min(900px, 94vh); flex-direction: column; }
:global(.sourcing-modal > .n-card-content) { display: flex; min-height: 0; flex: 1; flex-direction: column; overflow: hidden; }
.toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--surface-padding);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-card);
  background: var(--bg-surface);
}
.group-select { width: var(--field-width-md); }
.date-select { width: var(--field-width-md); }
.results {
  display: flex;
  min-height: 0;
  flex: 1;
  flex-direction: column;
  padding: var(--surface-padding);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-card);
  background: var(--bg-surface);
}
.pagination { display: flex; flex: 0 0 auto; justify-content: space-between; align-items: center; margin-top: auto; padding-top: var(--space-4); color: var(--text-secondary); }
.result-actions { display: flex; flex: 0 0 auto; justify-content: flex-end; gap: var(--space-3); padding-bottom: var(--space-3); }
.detail-modal { width: min(900px, 95vw); }
.detail-table { display: flex; height: min(65vh, 560px); min-height: 0; flex-direction: column; }
.detail-period { color: var(--text-secondary); margin-bottom: var(--space-2); }
.detail-error { color: var(--text-secondary); margin-bottom: var(--space-2); }
@media (max-width: 700px) { :global(.sourcing-modal > .n-card-content) { overflow: auto; } }
</style>
