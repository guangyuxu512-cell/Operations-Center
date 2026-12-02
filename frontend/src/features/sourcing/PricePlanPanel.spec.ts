import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NInputNumber, NMessageProvider } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import PricePlanPanel from './PricePlanPanel.vue'

const calls = vi.hoisted(() => ({ pricing: vi.fn(), savePricing: vi.fn() }))
vi.mock('./api', () => ({ sourcingApi: calls }))
const first = { status: 'configured', candidateId: 'c1', skuId: 's1', merchantCode: 'SYCF000001',
  captureVersion: 'a'.repeat(64), version: 2, normalPrice: '20.00', discountZhe: '5.00', listingPrice: '40.00',
  stages: [{ id: 'a', name: '前期', gift: '10.00' }, { id: 'b', name: '后期', gift: '5.00' }] }

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  calls.pricing.mockResolvedValue(first)
  calls.savePricing.mockResolvedValue({ ...first, version: 3 })
})
afterEach(() => { vi.unstubAllGlobals() })

it('显示 SKU 编码及可编辑的分阶段价格，并按当前版本保存', async () => {
  const Host = defineComponent({ render: () => h(NConfigProvider, null, { default: () => h(NMessageProvider, null,
    { default: () => h(PricePlanPanel, { candidateId: 'c1', skuId: 's1', skuName: '白色',
      merchantCode: 'SYCF000001', writable: true, supplierCost: '10.00' }) }) }) })
  const wrapper = mount(Host, { attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('SKU 编码：SYCF000001')
  expect(wrapper.text()).toContain('¥40.00')
  expect(wrapper.text()).toContain('¥15.00')
  expect(wrapper.text()).toContain('33.33%')
  wrapper.findAllComponents(NInputNumber)[0].vm.$emit('update:value', 30)
  await flushPromises()
  expect(wrapper.text()).toContain('¥60.00')
  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', 's1', expect.objectContaining({
    expectedVersion: 2, normalPrice: '30.00', discountZhe: '5.00',
    stages: [{ id: 'a', name: '前期', gift: '10.00' }, { id: 'b', name: '后期', gift: '5.00' }],
  }))
  wrapper.unmount()
})

it('运费未知时不虚构利润，切换 SKU 会加载各自方案', async () => {
  const Host = defineComponent({ props: ['skuId'], render() { return h(NConfigProvider, null,
    { default: () => h(NMessageProvider, null, { default: () => h(PricePlanPanel, { candidateId: 'c1',
      skuId: this.skuId, skuName: '白色', merchantCode: 'SYCF000001', writable: true, supplierCost: null }) }) }) } })
  calls.pricing.mockResolvedValueOnce(first).mockResolvedValueOnce({ status: 'not_configured', candidateId: 'c1',
    skuId: 's2', merchantCode: 'SYCF000002', captureVersion: 'a'.repeat(64), version: 0 })
  const wrapper = mount(Host, { props: { skuId: 's1' }, attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).not.toContain('33.33%')
  await wrapper.setProps({ skuId: 's2' })
  await flushPromises()
  expect(calls.pricing).toHaveBeenLastCalledWith('c1', 's2')
  expect(wrapper.text()).not.toContain('前期')
  wrapper.unmount()
})

it('没有定价方案时显示已有上货价，填写参数后显示计算价', async () => {
  calls.pricing.mockResolvedValue({ status:'not_configured', candidateId:'c1', skuId:'s1', merchantCode:'SYCF000001',
    captureVersion:'a'.repeat(64), version:0 })
  const Host = defineComponent({ render: () => h(NConfigProvider, null, { default: () => h(NMessageProvider, null,
    { default: () => h(PricePlanPanel, { candidateId:'c1', skuId:'s1', skuName:'白色', merchantCode:'SYCF000001',
      writable:true, supplierCost:null, currentListingPrice:'44.17' }) }) }) })
  const wrapper = mount(Host, { attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('当前上货价')
  expect(wrapper.text()).toContain('¥44.17')
  const inputs = wrapper.findAllComponents(NInputNumber)
  inputs[0].vm.$emit('update:value', 20)
  inputs[1].vm.$emit('update:value', 5)
  await flushPromises()
  expect(wrapper.text()).toContain('¥40.00')
  expect(wrapper.text()).not.toContain('¥44.17')
  wrapper.unmount()
})

it('添加阶段后能填写并保存该阶段', async () => {
  vi.stubGlobal('crypto', { randomUUID: () => 'stage-1' })
  calls.pricing.mockResolvedValue({ status:'not_configured', candidateId:'c1', skuId:'s1', merchantCode:'SYCF000001',
    captureVersion:'a'.repeat(64), version:0 })
  const Host = defineComponent({ render: () => h(NConfigProvider, null, { default: () => h(NMessageProvider, null,
    { default: () => h(PricePlanPanel, { candidateId:'c1', skuId:'s1', skuName:'白色', merchantCode:'SYCF000001',
      writable:true, supplierCost:null, currentListingPrice:'44.17' }) }) }) })
  const wrapper = mount(Host, { attachTo: document.body })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '添加阶段')!.trigger('click')
  await flushPromises()
  const row = wrapper.get('.pricing-plan .n-data-table-tbody .n-data-table-tr')
  await row.get('input').setValue('前期')
  const numbers = wrapper.findAllComponents(NInputNumber)
  numbers[0].vm.$emit('update:value', 30)
  numbers[1].vm.$emit('update:value', 5)
  numbers[2].vm.$emit('update:value', 10)
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', 's1', expect.objectContaining({
    expectedVersion:0, normalPrice:'30.00', discountZhe:'5.00',
    stages:[{ id:'stage-1', name:'前期', gift:'10.00' }],
  }))
  wrapper.unmount()
})
