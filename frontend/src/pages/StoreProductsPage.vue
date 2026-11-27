<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref } from 'vue'
import { NButton, NModal, NPagination, NSelect, NSpace, NTag, useMessage } from 'naive-ui'
import type { DataTableColumns, DataTableRowKey } from 'naive-ui'

import { api } from '@/api'
import { storeProductsApi, type ProductFilter, type ProductState, type StoreGroup, type StoreProduct, type StoreShop, type StoreSync } from '@/features/store-products/api'
import ContextSwitchBar from '@/shared/components/ContextSwitchBar.vue'
import DataTable from '@/shared/components/DataTable.vue'
import GroupManagerDialog from '@/shared/components/GroupManagerDialog.vue'
import { renderProductImage } from '@/shared/components/product-image'

const message = useMessage()
const permissions = ref(new Set<string>())
const shops = ref<StoreShop[]>([])
const groups = ref<StoreGroup[]>([])
const shopKey = ref<string | null>(null)
const state = ref<ProductFilter | null>(null)
const groupId = ref<string | null>(null)
const rows = ref<StoreProduct[]>([])
const page = ref(1)
const total = ref(0)
const pageSize = 20
const loading = ref(false)
const error = ref('')
const sync = ref<StoreSync | null>(null)
const starting = ref(false)
const groupDialog = ref(false)
const selectedKeys = ref<DataTableRowKey[]>([])
const moveDialog = ref(false)
const targetGroup = ref<string | null>(null)
const moving = ref(false)
let selectionScope = 0
let scope = 0
let requestId = 0
let pollTimer: number | undefined
let polling = false
let disposed = false
const pendingKeys = new Map<string, string>()

const can = (permission: string) => permissions.value.has(permission)
const keyFor = (shop: StoreShop) => JSON.stringify([shop.deviceId, shop.localShopId])
const currentShop = computed(() => shops.value.find(shop => keyFor(shop) === shopKey.value) ?? null)
const shopOptions = computed(() => shops.value.map(shop => ({
  label: `${shop.shopName || shop.platformShopId}${shop.deviceName ? ` · ${shop.deviceName}` : ''}${shop.available ? '' : '（不可同步）'}`,
  value: keyFor(shop),
})))
const groupOptions = computed(() => groups.value.map(group => ({ label: group.name, value: group.groupId })))
const moveOptions = computed(() => [{ label: '移出分组', value: '__ungroup__' }, ...groupOptions.value])
const filterGroupOptions = computed(() => [{ label: '全部分组', value: '' }, ...groupOptions.value])
const tabs = [{ key: 'all', label: '全部' }, { key: 'on_sale', label: '上架中' },
  { key: 'warehouse', label: '仓库中' }, { key: 'draft', label: '草稿箱' }]
const stateLabels: Record<ProductState, string> = { on_sale: '上架中', offline: '仓库中', forbidden: '仓库中（封禁）', draft: '草稿箱' }
const errorLabels: Record<string, string> = {
  SHOP_SESSION_EXPIRED: '抖店登录已失效', RPA_SESSION_UNAVAILABLE: '本机会话不可用',
  PLATFORM_REQUEST_FAILED: '平台请求失败', PLATFORM_PAGE_CHANGED: '商品列表已变化，请重新同步',
  PLATFORM_BUSINESS_REJECTED: '平台未接受请求', WORKER_TASK_LOST: '设备任务中断',
}
const syncText = computed(() => sync.value?.state === 'queued' ? '等待同步'
  : sync.value?.state === 'running' ? '同步中'
    : sync.value?.state === 'failed' ? (errorLabels[sync.value.errorCode ?? ''] ?? '同步失败')
      : sync.value?.state === 'succeeded' ? '已同步' : '')
const syncing = computed(() => sync.value?.state === 'queued' || sync.value?.state === 'running')

function formatPublishTime(value: number | null) {
  if (!value) return '—'
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' })
    .format(new Date(value * 1000)).replaceAll('/', '-')
}

const columns = computed<DataTableColumns<StoreProduct>>(() => [
  { type: 'selection', width: 50, disabled: () => !can('store_product.group') || moving.value },
  { title: '商品', key: 'productId', minWidth: 320, render: row => h('div', { class: 'product-cell' }, [
    renderProductImage(row.imageUrl), h('div', { class: 'product-cell__text' }, [h('div', row.name || '—'), h('div', row.productId)]),
  ]) },
  { title: '平台状态', key: 'state', width: 140, render: row => h(NTag,
    { size: 'small', bordered: false, type: row.state === 'on_sale' ? 'success' : 'default' },
    { default: () => stateLabels[row.state] }) },
  { title: '质量分', key: 'qualityScore', width: 100,
    render: row => row.qualityScore == null ? '—' : `${row.qualityScore}分` },
  { title: '上架日期', key: 'publishTime', width: 130, render: row => formatPublishTime(row.publishTime) },
  { title: '所属分组', key: 'groupName', minWidth: 180, render: row => can('store_product.group')
    ? h(NSelect, { value: row.groupId, options: groupOptions.value, clearable: true, placeholder: '未分组',
      'onUpdate:value': (value: string | null) => void move(row, value) })
    : (row.groupName || '未分组') },
])

async function loadProducts() {
  const shop = currentShop.value
  const thisScope = scope
  const id = ++requestId
  if (!shop) { rows.value = []; total.value = 0; return }
  loading.value = true
  error.value = ''
  try {
    const result = await storeProductsApi.products(shop.platformShopId, state.value, groupId.value,
      (page.value - 1) * pageSize, pageSize)
    if (thisScope !== scope || id !== requestId) return
    rows.value = result.items
    total.value = result.total
  } catch (failure) {
    if (thisScope === scope && id === requestId) error.value = failure instanceof Error ? failure.message : '加载失败'
  } finally {
    if (thisScope === scope && id === requestId) loading.value = false
  }
}

async function selectShop(key: string | null) {
  clearSelection()
  shopKey.value = key
  scope += 1
  const thisScope = scope
  requestId += 1
  rows.value = []
  total.value = 0
  page.value = 1
  sync.value = null
  const shop = currentShop.value
  if (!shop) return
  await Promise.all([
    loadProducts(),
    storeProductsApi.latest(shop.platformShopId).then(result => {
      if (thisScope === scope) sync.value = result.sync
    }).catch(failure => {
      if (thisScope === scope) message.error(failure instanceof Error ? failure.message : '同步状态加载失败')
    }),
  ])
}

function selectState(value: string) {
  clearSelection()
  state.value = value === 'all' ? null : value as ProductFilter
  page.value = 1
  void loadProducts()
}
function selectGroup(value: string) { clearSelection(); groupId.value = value || null; page.value = 1; void loadProducts() }
function selectPage(value: number) { page.value = value; void loadProducts() }

function clearSelection() { selectedKeys.value = []; selectionScope += 1; moveDialog.value = false }
function updateSelection(keys: DataTableRowKey[]) {
  const pageKeys = new Set(rows.value.map(row => `${row.state}:${row.productId}`))
  selectedKeys.value = [...new Set([...selectedKeys.value.filter(key => !pageKeys.has(String(key))),
    ...keys.filter(key => pageKeys.has(String(key)))])]
}

async function loadGroups() { groups.value = (await storeProductsApi.groups()).groups }

async function startSync() {
  const shop = currentShop.value
  if (!shop || starting.value || syncing.value) return
  const thisScope = scope
  starting.value = true
  try {
    const key = keyFor(shop)
    const requestKey = pendingKeys.get(key) ?? crypto.randomUUID()
    pendingKeys.set(key, requestKey)
    const result = await storeProductsApi.start(shop, requestKey)
    pendingKeys.delete(key)
    if (thisScope === scope) sync.value = result
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '同步未开始') }
  finally { starting.value = false }
}

async function refreshSync() {
  if (!syncing.value || !sync.value || polling) return
  const thisScope = scope, previous = sync.value
  polling = true
  try {
    const result = await storeProductsApi.sync(previous.syncId)
    if (thisScope !== scope || sync.value?.syncId !== previous.syncId) return
    sync.value = result
    if (result.state === 'succeeded') await loadProducts()
  } catch { /* Retain the last status and try again on the next tick. */ }
  finally { polling = false }
}

async function move(row: StoreProduct, target: string | null) {
  try {
    await storeProductsApi.move(row.platformShopId, row.productId, target)
    await Promise.all([loadProducts(), loadGroups()])
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '分组修改失败') }
}
async function createGroup(name: string) { await storeProductsApi.createGroup(name); await loadGroups() }
async function renameGroup(id: string, name: string) {
  await storeProductsApi.renameGroup(id, name); await Promise.all([loadGroups(), loadProducts()])
}
async function deleteGroup(id: string) {
  await storeProductsApi.deleteGroup(id)
  if (groupId.value === id) { clearSelection(); groupId.value = null; page.value = 1 }
  await Promise.all([loadGroups(), loadProducts()])
}
async function moveSelected() {
  const shop = currentShop.value
  if (!shop || !selectedKeys.value.length || !targetGroup.value || moving.value) return
  const keys = selectedKeys.value.map(String)
  const ids = [...new Set(keys.map(key => key.slice(key.indexOf(':') + 1)))]
  if (ids.length > 1000) { message.error('一次最多移动 1000 件商品'); return }
  const thisScope = selectionScope
  moving.value = true
  try {
    const result = await storeProductsApi.moveMany(shop.platformShopId, ids,
      targetGroup.value === '__ungroup__' ? null : targetGroup.value)
    if (thisScope === selectionScope) {
      const submitted = new Set(keys)
      selectedKeys.value = selectedKeys.value.filter(key => !submitted.has(String(key)))
      moveDialog.value = false
      await Promise.all([loadGroups(), loadProducts()])
      message.success(`已移动 ${result.updated} 件商品`)
    }
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '分组修改失败') }
  finally { moving.value = false }
}

onMounted(async () => {
  try {
    const info = await api.permissions() as { items: { id: string; canGrant: boolean }[] }
    permissions.value = new Set(info.items.filter(item => item.canGrant).map(item => item.id))
    const [shopResult] = await Promise.all([storeProductsApi.shops(), loadGroups()])
    if (disposed) return
    shops.value = shopResult.shops
    const initial = shops.value.find(shop => shop.available) ?? shops.value[0]
    if (initial) await selectShop(keyFor(initial))
  } catch (failure) { error.value = failure instanceof Error ? failure.message : '加载失败' }
  if (!disposed) pollTimer = window.setInterval(() => void refreshSync(), 5000)
})
onBeforeUnmount(() => { disposed = true; scope += 1; if (pollTimer) window.clearInterval(pollTimer) })
</script>

<template>
  <div class="page-container store-page">
    <ContextSwitchBar label="店铺商品状态" appearance="framed" :items="tabs"
      :active-key="state ?? 'all'" @select="selectState" />
    <section class="toolbar">
      <div class="toolbar-group">
        <NSelect key="shop" :value="shopKey" :options="shopOptions" class="shop-select" placeholder="选择店铺" @update:value="selectShop" />
        <NSelect key="group" :value="groupId ?? ''" :options="filterGroupOptions" class="group-select" @update:value="selectGroup" />
        <span v-if="syncText" key="sync" class="sync-state">{{ syncText }}</span>
      </div>
      <div class="toolbar-group">
        <NButton v-if="can('store_product.read')" @click="groupDialog = true">分组管理</NButton>
        <NButton v-if="can('store_product.group')" :disabled="!selectedKeys.length || moving"
          @click="targetGroup = null; moveDialog = true">移动分组<span v-if="selectedKeys.length">（{{ selectedKeys.length }}）</span></NButton>
        <NButton v-if="can('store_product.sync')" key="refresh" type="primary" :loading="starting || syncing"
          :disabled="!currentShop?.available" @click="startSync">同步商品</NButton>
      </div>
    </section>
    <section class="results">
      <DataTable :columns="columns" :data="rows" :loading="loading" :error="error" :scroll-x="700"
        :row-key="row => `${(row as StoreProduct).state}:${(row as StoreProduct).productId}`"
        :checked-row-keys="selectedKeys" viewport="fill" show-header-when-empty empty-description="暂无店铺商品"
        @update:checked-row-keys="updateSelection" @retry="loadProducts" />
      <div class="pagination"><span>共 {{ total }} 条</span>
        <NPagination :page="page" :page-size="pageSize" :item-count="total" @update:page="selectPage" />
      </div>
    </section>
    <GroupManagerDialog v-model:show="groupDialog" :groups="groups" :can-create="can('store_product.group')"
      :can-rename="can('store_product.group')" :can-delete="can('store_product.group')"
      :create="createGroup" :rename="renameGroup" :remove="deleteGroup" />
    <NModal v-model:show="moveDialog" preset="dialog" title="移动分组">
      <NSelect v-model:value="targetGroup" :options="moveOptions" placeholder="选择分组" />
      <template #action><NSpace><NButton @click="moveDialog = false">取消</NButton>
        <NButton type="primary" :loading="moving" :disabled="!targetGroup" @click="moveSelected">确定</NButton></NSpace></template>
    </NModal>
  </div>
</template>

<style scoped>
.store-page { height: 100%; min-height: 0; }
.toolbar { display: flex; flex: 0 0 auto; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: var(--space-3); padding: var(--surface-padding); border: 1px solid var(--border-subtle);
  border-radius: var(--radius-card); background: var(--bg-surface); }
.shop-select, .group-select { width: var(--field-width-md); }
.toolbar-group { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-3); }
.sync-state { color: var(--text-secondary); }
.results { display: flex; min-height: 0; flex: 1; flex-direction: column; padding: var(--surface-padding);
  border: 1px solid var(--border-subtle); border-radius: var(--radius-card); background: var(--bg-surface); }
.pagination { display: flex; flex: 0 0 auto; justify-content: space-between; align-items: center;
  margin-top: auto; padding-top: var(--space-4); color: var(--text-secondary); }
:deep(.product-cell) { display: flex; align-items: center; gap: var(--space-2); }
:deep(.product-cell__text) { min-width: 0; overflow-wrap: anywhere; }
</style>
