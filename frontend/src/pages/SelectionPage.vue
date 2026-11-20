<script setup lang="ts">
import { computed, h, onMounted, ref, watch } from 'vue'
import {
  NButton, NInput, NModal, NPagination, NPopconfirm, NSelect, NSpace, NTag, NTooltip, useMessage,
} from 'naive-ui'
import type { DataTableColumns, DataTableRowKey } from 'naive-ui'

import { api, type Candidate, type Capabilities, type Group, type Strategy } from '@/api'
import ContextSwitchBar from '@/shared/components/ContextSwitchBar.vue'
import DataTable from '@/shared/components/DataTable.vue'

const message = useMessage()
const tabs = [{ key: 'candidates', label: '候选池' }, { key: 'strategies', label: '选品策略' }]
const activeTab = ref('candidates')
const groups = ref<Group[]>([])
const groupId = ref<string | null>(null)
const candidates = ref<Candidate[]>([])
const selectedKeys = ref<DataTableRowKey[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const loading = ref(false)
const error = ref('')
const permissions = ref(new Set<string>())
const capabilities = ref<Capabilities>({ selectionExecution: false, centralSchedule: false, collector: false })
const strategies = ref<Strategy[]>([])
const strategyLoading = ref(false)
const strategyError = ref('')
let candidateRequest = 0

const groupOptions = computed(() => [
  { label: '全部分组', value: '' },
  ...groups.value.map(group => ({ label: group.name, value: group.groupId })),
])
const selectedGroup = computed(() => groups.value.find(group => group.groupId === groupId.value) ?? null)
const targetOptions = computed(() => groups.value.map(group => ({ label: group.name, value: group.groupId })))
const can = (permission: string) => permissions.value.has(permission)

const columns: DataTableColumns<Candidate> = [
  { type: 'selection', disabled: () => !can('candidate.move'), width: 50 },
  { title: '商品 ID', key: 'productId', minWidth: 220 },
  { title: '类目', key: 'categoryPath', minWidth: 280,
    render: row => row.categoryPath.length ? row.categoryPath.join(' / ') : '—' },
]

const strategyColumns = computed<DataTableColumns<Strategy>>(() => [
  { title: '策略名称', key: 'name', minWidth: 220 },
  { title: '状态', key: 'enabled', width: 120,
    render: row => h(NTag, { type: row.enabled ? 'success' : 'default', size: 'small', bordered: false },
      { default: () => row.enabled ? '启用' : '停用' }) },
  { title: '操作', key: 'actions', width: 190, render: row => h(NSpace, { size: 14 }, {
    default: () => [
      can('strategy.write') ? h(NButton, { text: true, type: 'primary', onClick: () => openStrategy(row) },
        { default: () => '编辑' }) : null,
      can('selection.run') ? h(NTooltip, {}, {
        trigger: () => h('span', [
          h(NButton, { text: true, type: 'primary', disabled: !capabilities.value.selectionExecution,
            onClick: () => runStrategy(row) }, { default: () => '立即获取' }),
        ]),
        default: () => capabilities.value.selectionExecution ? '立即获取' : 'Worker 选品尚未接入',
      }) : null,
    ],
  }) },
])

async function loadGroups() {
  const result = await api.groups()
  groups.value = result.groups
  if (groupId.value && !result.groups.some(group => group.groupId === groupId.value)) groupId.value = null
}

async function loadCandidates() {
  const current = ++candidateRequest
  loading.value = true
  error.value = ''
  try {
    const result = await api.candidates(groupId.value, (page.value - 1) * pageSize, pageSize)
    if (current !== candidateRequest) return
    if (page.value > 1 && result.total > 0 && result.items.length === 0) {
      page.value = Math.ceil(result.total / pageSize)
      return
    }
    candidates.value = result.items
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

function selectGroup(value: string) {
  groupId.value = value || null
  selectedKeys.value = []
  page.value = 1
  void loadCandidates()
}

const groupDialog = ref(false)
const groupName = ref('')
const editingGroup = ref<Group | null>(null)
const savingGroup = ref(false)
function openGroup(group: Group | null) {
  editingGroup.value = group
  groupName.value = group?.name ?? ''
  groupDialog.value = true
}
async function saveGroup() {
  const name = groupName.value.trim()
  if (!name || savingGroup.value) return false
  savingGroup.value = true
  try {
    if (editingGroup.value) await api.renameGroup(editingGroup.value.groupId, name)
    else await api.createGroup(name)
    await loadGroups()
    message.success('已保存')
    return true
  } catch (failure) {
    message.error(failure instanceof Error ? failure.message : '保存失败')
    return false
  } finally { savingGroup.value = false }
}
async function submitGroup() {
  if (await saveGroup()) groupDialog.value = false
}
async function deleteGroup() {
  if (!selectedGroup.value) return
  try {
    await api.deleteGroup(selectedGroup.value.groupId)
    groupId.value = null
    page.value = 1
    await Promise.all([loadGroups(), loadCandidates()])
    message.success('已删除')
  } catch (failure) { message.error(failure instanceof Error ? failure.message : '删除失败') }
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

const strategyDialog = ref(false)
const editingStrategy = ref<Strategy | null>(null)
const strategyName = ref('')
const aiCriteria = ref('')
function openStrategy(strategy: Strategy) {
  editingStrategy.value = strategy
  strategyName.value = strategy.name
  aiCriteria.value = typeof strategy.conditions.aiCriteria === 'string' ? strategy.conditions.aiCriteria : ''
  strategyDialog.value = true
}
async function saveStrategy() {
  if (!editingStrategy.value || !strategyName.value.trim()) return false
  try {
    await api.updateStrategy(editingStrategy.value, strategyName.value.trim(), aiCriteria.value.trim() || null)
    await loadStrategies()
    message.success('已保存')
    return true
  } catch (failure) {
    message.error(failure instanceof Error ? failure.message : '保存失败')
    return false
  }
}
async function submitStrategy() {
  if (await saveStrategy()) strategyDialog.value = false
}
async function runStrategy(strategy: Strategy) {
  try { await api.runStrategy(strategy.strategyId); message.success('已发起') }
  catch (failure) { message.error(failure instanceof Error ? failure.message : '发起失败') }
}

watch(page, () => { selectedKeys.value = []; void loadCandidates() })
watch(activeTab, tab => { if (tab === 'strategies' && can('strategy.read')) void loadStrategies() })
onMounted(async () => {
  try {
    const info = await api.permissions() as { items: { id: string; canGrant: boolean }[] }
    permissions.value = new Set(info.items.filter(item => item.canGrant).map(item => item.id))
    await Promise.all([loadGroups(), loadCandidates(), api.capabilities().then(value => { capabilities.value = value })])
  } catch (failure) { error.value = failure instanceof Error ? failure.message : '加载失败' }
})
</script>

<template>
  <div class="page-container selection-page">
    <ContextSwitchBar label="选品切换" appearance="framed" :items="tabs" :active-key="activeTab" @select="activeTab = $event" />
    <template v-if="activeTab === 'candidates'">
      <section class="toolbar">
        <NSelect :value="groupId ?? ''" :options="groupOptions" class="group-select" @update:value="selectGroup" />
        <NSpace>
          <NButton v-if="can('group.create')" @click="openGroup(null)">新建分组</NButton>
          <NButton v-if="selectedGroup && can('group.update')" @click="openGroup(selectedGroup)">重命名</NButton>
          <NPopconfirm v-if="selectedGroup && can('group.delete')" @positive-click="deleteGroup">
            <template #trigger><NButton>删除分组</NButton></template>
            确认删除该分组？
          </NPopconfirm>
          <NButton v-if="can('candidate.move')" :disabled="!selectedKeys.length"
            @click="targetGroup = null; moveDialog = true">移动分组</NButton>
        </NSpace>
      </section>
      <section class="results">
        <DataTable :columns="columns" :data="candidates" :loading="loading" :error="error"
          :row-key="row => (row as Candidate).candidateId" :checked-row-keys="selectedKeys"
          show-header-when-empty empty-description="今日暂无候选商品"
          @update:checked-row-keys="selectedKeys = $event" @retry="loadCandidates" />
        <div class="pagination">
          <span>共 {{ total }} 条</span>
          <NPagination v-model:page="page" :page-size="pageSize" :item-count="total" />
        </div>
      </section>
    </template>
    <section v-else class="results">
      <DataTable :columns="strategyColumns" :data="strategies" :loading="strategyLoading" :error="strategyError"
        show-header-when-empty empty-description="暂无选品策略" @retry="loadStrategies" />
    </section>

    <NModal v-model:show="groupDialog" preset="dialog" :title="editingGroup ? '重命名' : '新建分组'">
      <NInput v-model:value="groupName" maxlength="100" placeholder="分组名称" />
      <template #action>
        <NSpace><NButton @click="groupDialog = false">取消</NButton>
          <NButton type="primary" :loading="savingGroup" @click="submitGroup">保存</NButton></NSpace>
      </template>
    </NModal>
    <NModal v-model:show="moveDialog" preset="dialog" title="移动分组">
      <NSelect v-model:value="targetGroup" :options="targetOptions" placeholder="选择分组" />
      <template #action>
        <NSpace><NButton @click="moveDialog = false">取消</NButton>
          <NButton type="primary" :loading="moving" @click="submitMove">确定</NButton></NSpace>
      </template>
    </NModal>
    <NModal v-model:show="strategyDialog" preset="dialog" title="编辑策略">
      <div class="strategy-form">
        <NInput v-model:value="strategyName" maxlength="120" placeholder="策略名称" />
        <NInput v-model:value="aiCriteria" type="textarea" maxlength="2000" placeholder="AI 判断条件" />
      </div>
      <template #action>
        <NSpace><NButton @click="strategyDialog = false">取消</NButton>
          <NButton type="primary" @click="submitStrategy">保存</NButton></NSpace>
      </template>
    </NModal>
  </div>
</template>

<style scoped>
.selection-page { height: 100%; min-height: 0; }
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
.pagination { display: flex; justify-content: space-between; align-items: center; margin-top: auto; padding-top: var(--space-4); color: var(--text-secondary); }
.strategy-form { display: grid; gap: var(--space-3); }
</style>
