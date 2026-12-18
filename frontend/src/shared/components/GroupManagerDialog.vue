<script setup lang="ts">
import { computed, h, ref, watch } from 'vue'
import { NButton, NInput, NSelect, NModal, NPopconfirm, NSpace, useMessage, type DataTableColumns } from 'naive-ui'
import DataTable from './DataTable.vue'

type Group = { groupId: string; name: string; productCount: number }
const props = defineProps<{
  show: boolean; groups: Group[]; canCreate: boolean; canRename: boolean; canDelete: boolean
  ledgerRules?: {value: string; label: string}[]
  create: (name: string, rule?: string) => Promise<void>; rename: (id: string, name: string) => Promise<void>
  remove: (id: string) => Promise<void>
}>()
const emit = defineEmits<{ 'update:show': [value: boolean] }>()
const message = useMessage()
const name = ref('')
const ledgerRule = ref<string | null>(null)
const editing = ref<Group | null>(null)
const busy = ref(false)
const tableHeight = computed(() => {
  const height = props.groups.length ? Math.min(340, Math.max(150, 50 + props.groups.length * 54)) : 260
  return `min(${height}px, 48vh)`
})
watch(() => props.show, value => { if (!value) { name.value = ''; editing.value = null; ledgerRule.value = null } })

async function submit() {
  const value = name.value.trim()
  if (!value) { message.error('请输入分组名称'); return }
  if (busy.value || (editing.value ? !props.canRename : !props.canCreate)) return
  busy.value = true
  try {
    if (editing.value) await props.rename(editing.value.groupId, value)
    else if (props.ledgerRules?.length) {
      if (!ledgerRule.value) { message.warning('请选择任务模板或不登记'); return }
      await props.create(value, ledgerRule.value)
      ledgerRule.value = null
    } else await props.create(value)
    name.value = ''; editing.value = null
    message.success('已保存')
  } catch (error) { message.error(error instanceof Error ? error.message : '保存失败') }
  finally { busy.value = false }
}
async function remove(group: Group) {
  if (busy.value || !props.canDelete) return
  busy.value = true
  try {
    await props.remove(group.groupId)
    if (editing.value?.groupId === group.groupId) { editing.value = null; name.value = '' }
    message.success('已删除')
  } catch (error) { message.error(error instanceof Error ? error.message : '删除失败') }
  finally { busy.value = false }
}
const columns = computed<DataTableColumns<Group>>(() => [
  { title: '分组名称', key: 'name', ellipsis: { tooltip: true } },
  { title: '商品数量', key: 'productCount', align: 'center', width: 110 },
  { title: '操作', key: 'actions', width: 160, render: group => h(NSpace, {}, { default: () => [
    props.canRename ? h(NButton, { text: true, type: 'primary', disabled: busy.value,
      onClick: () => { editing.value = group; name.value = group.name } }, { default: () => '重命名' }) : null,
    props.canDelete ? h(NPopconfirm, { positiveText: '确认', negativeText: '取消', onPositiveClick: () => remove(group) }, {
      trigger: () => h(NButton, { text: true, type: 'error', disabled: busy.value }, { default: () => '删除' }),
      default: () => `确认删除“${group.name}”？有商品的分组请先移动商品。`,
    }) : null,
  ] }) },
])
</script>

<template>
  <NModal :show="show" preset="card" title="分组管理" class="group-manager"
    style="width: min(700px, calc(100vw - 32px))"
    @update:show="emit('update:show', $event)">
    <NSpace v-if="canCreate || editing" align="center" class="group-form">
      <NInput v-model:value="name" :maxlength="100" placeholder="分组名称" aria-label="分组名称" @keyup.enter="submit" />
      <NSelect v-if="!editing && ledgerRules?.length" v-model:value="ledgerRule" :options="ledgerRules"
        aria-label="任务登记" placeholder="选择任务模板或不登记" style="width: 207px" />
      <NButton type="primary" :loading="busy" @click="submit">{{ editing ? '保存' : '新增' }}</NButton>
      <NButton v-if="editing" @click="editing = null; name = ''">取消</NButton>
    </NSpace>
    <div class="group-table" :style="{ height: tableHeight }"><DataTable :columns="columns" :data="groups" :row-key="row => (row as Group).groupId"
      viewport="fill" show-header-when-empty empty-description="暂无分组" /></div>
  </NModal>
</template>

<style scoped>
.group-form { margin-bottom: 16px; }
.group-table { display: flex; min-height: 0; }
</style>
