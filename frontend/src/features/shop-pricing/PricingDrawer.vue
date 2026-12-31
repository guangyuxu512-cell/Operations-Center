<script setup lang="ts">
import { ref, watch } from 'vue'
import {
  NAlert, NButton, NCollapse, NCollapseItem, NDivider, NDrawer, NDrawerContent,
  NFlex, NForm, NFormItem, NGrid, NGi, NInput, NPopconfirm, NText,
} from 'naive-ui'
import { initialTerms, shopPricing, type Shop, type Terms } from './api'

const props = defineProps<{ shop: Shop; canEdit: boolean }>()
const emit = defineEmits<{ close: []; saved: [shop: Shop] }>()
const form = ref<Terms>(props.shop.terms ? JSON.parse(JSON.stringify(props.shop.terms)) : initialTerms())
const cost = ref('')
const shipping = ref('')
const result = ref<{ targetPrice: string; price: string }>()
const error = ref('')
const busy = ref(false)
let revision = 0
watch([form, cost, shipping], () => { revision++; result.value = undefined; error.value = '' }, { deep: true })
async function preview() {
  const current = revision
  try {
    const value = await shopPricing.preview(form.value, cost.value, shipping.value)
    if (current === revision) { result.value = value; error.value = '' }
  } catch (e) { if (current === revision) error.value = (e as Error).message }
}
async function save(terms: Terms | null) {
  if (busy.value || !props.canEdit) return
  busy.value = true
  revision++
  error.value = ''
  try {
    const saved = await shopPricing.save(props.shop, terms)
    const shop = saved.shops.find(item => item.platformShopId === props.shop.platformShopId)
    if (!shop) throw new Error('保存后未能确认当前店铺，请刷新核对')
    emit('saved', shop)
  } catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}
</script>

<template>
  <NDrawer show :width="568" :mask-closable="!busy" :close-on-esc="!busy"
    @update:show="value => { if (!value) emit('close') }">
    <NDrawerContent :title="shop.shopName + ' · 定价与优惠'" :closable="!busy">
      <NText depth="3">抖店 {{ shop.platformShopId }}　{{ shop.terms ? '版本 ' + shop.version : '尚未设置' }}</NText>
      <NDivider title-placement="left">上架定价</NDivider>
      <NForm :disabled="!canEdit || busy" label-placement="top">
        <NGrid :cols="4" :x-gap="12">
          <NGi><NFormItem label="定价系数"><NInput v-model:value="form.coefficient" /></NFormItem></NGi>
          <NGi><NFormItem label="固定加价（元）"><NInput v-model:value="form.markup" /></NFormItem></NGi>
          <NGi><NFormItem label="预留运费（元）"><NInput v-model:value="form.reserve" /></NFormItem></NGi>
          <NGi><NFormItem label="商品折扣（折）">
            <NInput :value="form.discountZhe ?? ''" placeholder="七折填 7，不打折留空" @update:value="value => form.discountZhe = value || null" />
          </NFormItem></NGi>
        </NGrid>
        <NCollapse>
          <NCollapseItem title="定价公式" name="formula">
            <NFormItem label="成交价"><NInput v-model:value="form.targetFormula" /></NFormItem>
            <NFormItem label="上架标价"><NInput v-model:value="form.listingFormula" /></NFormItem>
            <NText depth="3">成交价公式可用货款、固定加价、定价系数、实际运费、预留运费、折扣。上架标价还可用成交价。货款已乘采购数量，实际运费按报价只加一次。</NText>
          </NCollapseItem>
        </NCollapse>
      </NForm>
      <NDivider title-placement="left">优惠</NDivider>
      <NFlex vertical>
        <NGrid :cols="12" :x-gap="12">
          <NGi :span="4"><NText depth="3">优惠类型</NText></NGi>
          <NGi :span="6"><NText depth="3">优惠内容</NText></NGi>
        </NGrid>
        <NGrid v-if="form.discountZhe" :cols="12" :x-gap="12">
          <NGi :span="4">商品折扣</NGi>
          <NGi :span="8">{{ form.discountZhe }} 折　<NText depth="3">跟随上方设置</NText></NGi>
        </NGrid>
        <NGrid v-for="(offer, i) in form.offers" :key="i" :cols="12" :x-gap="12">
          <NGi :span="4"><NInput v-model:value="offer.type" :disabled="!canEdit || busy" placeholder="如新人礼金" /></NGi>
          <NGi :span="6"><NInput v-model:value="offer.content" :disabled="!canEdit || busy" placeholder="如 5 元" /></NGi>
          <NGi :span="2"><NButton v-if="canEdit" quaternary type="error" :disabled="busy" @click="form.offers.splice(i, 1)">删除</NButton></NGi>
        </NGrid>
        <NButton v-if="canEdit" dashed block :disabled="busy" @click="form.offers.push({ type: '', content: '' })">＋ 添加优惠</NButton>
        <NText depth="3">营销 AI 按店读取。保存配置不会创建活动或发券。</NText>
      </NFlex>
      <NDivider title-placement="left">试算一件</NDivider>
      <NGrid :cols="12" :x-gap="12" item-style="align-self: end">
        <NGi :span="5"><NText depth="3">货款（元）</NText><NInput v-model:value="cost" placeholder="货款（元）" /></NGi>
        <NGi :span="5"><NText depth="3">实际运费（元）</NText><NInput v-model:value="shipping" placeholder="实际运费（元）" /></NGi>
        <NGi :span="2"><NButton :disabled="busy || !cost || !shipping" @click="preview">试算</NButton></NGi>
      </NGrid>
      <NDivider v-if="result" />
      <NFlex v-if="result" justify="space-between">
        <NText>目标成交价　¥{{ result.targetPrice }}</NText>
        <NText strong type="primary">上架标价　¥{{ result.price }}</NText>
      </NFlex>
      <template #footer>
        <NFlex vertical class="app-field">
          <NAlert v-if="error" type="error">{{ error }}</NAlert>
          <NFlex justify="space-between">
            <NPopconfirm v-if="shop.terms && canEdit" @positive-click="save(null)">
              <template #trigger><NButton quaternary type="error" :disabled="busy">清空本店配置</NButton></template>
              仅清空本店配置，已上架商品不变。
            </NPopconfirm>
            <NFlex>
              <NButton :disabled="busy" @click="emit('close')">关闭</NButton>
              <NButton v-if="canEdit" type="primary" :loading="busy" @click="save(form)">保存设置</NButton>
            </NFlex>
          </NFlex>
        </NFlex>
      </template>
    </NDrawerContent>
  </NDrawer>
</template>
