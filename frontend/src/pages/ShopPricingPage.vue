<script setup lang="ts">
import { computed, h, onMounted, ref } from 'vue'
import { NButton, NFlex, NInput, NTag, NText, useMessage, type DataTableColumns } from 'naive-ui'
import DataTable from '@/shared/components/DataTable.vue'
import { shopPricing, type Shop } from '@/features/shop-pricing/api'
import PricingDrawer from '@/features/shop-pricing/PricingDrawer.vue'

const message = useMessage()
const shops = ref<Shop[]>([])
const query = ref('')
const active = ref<Shop | null>(null)
const loading = ref(false)
const canEdit = ref(false)
const error = ref('')
const rows = computed(() => shops.value.filter(shop => (shop.shopName + ' ' + shop.platformShopId)
  .toLowerCase().includes(query.value.trim().toLowerCase())))
async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await shopPricing.list()
    shops.value = data.shops
    canEdit.value = data.canEdit
  } catch (e) { error.value = (e as Error).message }
  finally { loading.value = false }
}
function saved(shop: Shop) {
  shops.value = shops.value.map(item => item.platformShopId === shop.platformShopId ? shop : item)
  active.value = null
  message.success(shop.shopName + ' 已保存')
}
const columns = computed<DataTableColumns<Shop>>(() => [
  { title: '店铺', key: 'shopName', width: 208, render: row => h('div', [
    h('strong', row.shopName || row.platformShopId),
    h('div', [h(NText, { depth: 3 }, () => '抖店 ' + row.platformShopId + (row.available ? '' : ' · 离线'))]),
  ]) },
  { title: '定价系数', key: 'coefficient', width: 102, render: row => row.terms?.coefficient ?? '—' },
  { title: '固定加价', key: 'markup', width: 108, render: row => row.terms ? '¥' + row.terms.markup : '—' },
  { title: '预留运费', key: 'reserve', width: 108, render: row => row.terms ? '¥' + row.terms.reserve : '—' },
  { title: '优惠', key: 'offers', minWidth: 245, render: row => row.offers.length ?
    h(NFlex, { size: 6 }, () => row.offers.map(item => h(NTag, { bordered: false, size: 'small', type: 'info' },
      () => item.type + ' ' + item.content))) : row.terms ? '无' : '—' },
  { title: '状态', key: 'state', width: 98, render: row => h(NTag,
    { type: row.terms ? 'success' : 'default', bordered: false, size: 'small' }, () => row.terms ? '已设置' : '未设置') },
  { title: '操作', key: 'action', width: 83, render: row => h(NButton, {
    text: true, type: 'primary', onClick: () => { active.value = row },
  }, () => canEdit.value ? (row.terms ? '编辑' : '设置') : '查看') },
])
onMounted(load)
</script>

<template>
  <div class="page-container">
    <NFlex justify="space-between" align="center">
      <NFlex align="center">
        <strong>定价与优惠</strong>
        <NText depth="3">工作站同步 {{ shops.length }} 家店 · 已设置 {{ shops.filter(s => s.terms).length }} 家</NText>
      </NFlex>
      <NFlex :wrap="false" align="center">
        <NInput v-model:value="query" clearable placeholder="搜索店铺或抖店编号" class="app-field--md" />
        <NButton :loading="loading" @click="load">刷新</NButton>
      </NFlex>
    </NFlex>
    <DataTable :columns="columns" :data="rows" :row-key="(row: Shop) => row.platformShopId" :scroll-x="960"
      :loading="loading" :error="error" empty-description="暂无匹配的店铺" @retry="load" />
    <PricingDrawer v-if="active" :shop="active" :can-edit="canEdit" @close="active = null" @saved="saved" />
  </div>
</template>
