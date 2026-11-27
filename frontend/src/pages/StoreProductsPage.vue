<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref } from 'vue'
import { NButton, NInput, NModal, NPagination, NPopconfirm, NSelect, NSpace, NTag, useMessage } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'

import { api } from '@/api'
import { storeProductsApi, type ProductFilter, type ProductState, type StoreGroup, type StoreProduct, type StoreShop, type StoreSync } from '@/features/store-products/api'
import ContextSwitchBar from '@/shared/components/ContextSwitchBar.vue'
import DataTable from '@/shared/components/DataTable.vue'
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
const groupName = ref('')
const editingGroup = ref<StoreGroup | null>(null)
const savingGroup = ref(false)
let scope = 0
let requestId = 0
let pollTimer: number | undefined
let polling = false
let disposed = false
const pendingKeys = new Map<string, string>()

const can = (permission: string) => permissions.value.has(permission)
const keyFor = (shop: StoreShop) => JSON.stringify([shop.deviceId, shop.localShopId])
const currentShop = computed(() => shops.value.find(shop => keyFor(shop) === shopKey.value) ?? null)
const selectedGroup = computed(() => groups.value.find(group => group.groupId === groupId.value) ?? null)
const shopOptions = computed(() => shops.value.map(shop => ({
  label: `${shop.shopName || shop.platformShopId}${shop.deviceName ? ` · ${shop.deviceName}` : ''}${shop.available ? '' : '（不可同步）'}`,
  value: keyFor(shop),
})))
const groupOptions = computed(() => groups.value.map(group => ({ label: group.name, value: group.groupId })))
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

const columns = computed<DataTableColumns<StoreProduct>>(() => [
  { title: '商品', key: 'productId', minWidth: 320, render: row => h('div', { class: 'product-cell' }, [
    renderProductImage(row.imageUrl), h('div', { class: 'product-cell__text' }, [h('div', row.name || '—'), h('div', row.productId)]),
  ]) },
  { title: '平台状态', key: 'state', width: 140, render: row => h(NTag,
    { size: 'small', bordered: false, type: row.state === 'on_sale' ? 'success' : 'default' },
    { default: () => stateLabels[row.state] }) },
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
  state.value = value === 'all' ? null : value as ProductFilter
  page.value = 1
  void loadProducts()
}
function selectGroup(value: string) { groupId.value = value || null; page.value = 1; void loadProducts() }
function selectPage(value: number) { page.value = value; void loadProducts() }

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
function openGroup(group: StoreGroup | null) {
  editingGroup.value = group
  groupName.value = group?.name ?? ''
  groupDialog.value = true
}
async function saveGroup() {
  const name = groupName.value.trim()
  if (!name || savingGroup.value) return
  savingGroup.value = true
  try {
    if (editingGroup.value) await storeProductsApi.renameGroup(editingGroup.value.groupId, name)
    else await storeProductsApi.createGroup(name)
    groupDialog.value = false
    await Promise.all([loadGroups(), loadProducts()])
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '分组保存失败') }
  finally { savingGroup.value = false }
}
async function deleteGroup() {
  if (!selectedGroup.value) return
  try {
    await storeProductsApi.deleteGroup(selectedGroup.value.groupId)
    groupId.value = null
    await Promise.all([loadGroups(), loadProducts()])
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '分组删除失败') }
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
        <NButton v-if="can('store_product.group')" key="create" @click="openGroup(null)">新建分组</NButton>
        <NButton v-if="selectedGroup && can('store_product.group')" key="rename" @click="openGroup(selectedGroup)">重命名</NButton>
        <NPopconfirm v-if="selectedGroup && can('store_product.group')" key="delete" @positive-click="deleteGroup">
          <template #trigger><NButton>删除分组</NButton></template>确认删除该分组？
        </NPopconfirm>
        <NButton v-if="can('store_product.sync')" key="refresh" type="primary" :loading="starting || syncing"
          :disabled="!currentShop?.available" @click="startSync">同步商品</NButton>
      </div>
    </section>
    <section class="results">
      <DataTable :columns="columns" :data="rows" :loading="loading" :error="error" :scroll-x="700"
        :row-key="row => `${(row as StoreProduct).state}:${(row as StoreProduct).productId}`"
        viewport="fill" show-header-when-empty empty-description="暂无店铺商品" @retry="loadProducts" />
      <div class="pagination"><span>共 {{ total }} 条</span>
        <NPagination :page="page" :page-size="pageSize" :item-count="total" @update:page="selectPage" />
      </div>
    </section>
    <NModal v-model:show="groupDialog" preset="dialog" :title="editingGroup ? '重命名' : '新建分组'">
      <NInput v-model:value="groupName" maxlength="100" placeholder="分组名称" />
      <template #action><NSpace><NButton @click="groupDialog = false">取消</NButton>
        <NButton type="primary" :loading="savingGroup" @click="saveGroup">保存</NButton></NSpace></template>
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
