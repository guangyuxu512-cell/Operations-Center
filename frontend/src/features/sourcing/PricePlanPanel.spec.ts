import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NInputNumber, NMessageProvider } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import PricePlanPanel from './PricePlanPanel.vue'
import type { ProductPricingPlan } from './api'

const calls = vi.hoisted(() => ({ pricing: vi.fn(), savePricing: vi.fn() }))
vi.mock('./api', () => ({ sourcingApi: calls }))

const plan: ProductPricingPlan = {
  status: 'configured', candidateId: 'c1', captureVersion: 'a'.repeat(64), version: 2, discountZhe: '5.00',
  transferred: false, transferPending: false,
  stages: [{ id: 'a', name: '前期', gift: '10.00' }, { id: 'b', name: '后期', gift: '5.00' }],
  skus: [
    { skuId: 's1', name: '白色', merchantCode: 'SYCF000001', matched: true,
      normalPrice: '20.00', listingPrice: '40.00', supplierCost: '10.00', priceBasis: 'normal' },
    { skuId: 's2', name: '黑色', merchantCode: 'SYCF000002', matched: true,
      normalPrice: '24.00', listingPrice: '48.00', supplierCost: '15.00', priceBasis: 'normal' },
  ],
}
const mountPlan = () => mount(defineComponent({ render: () => h(NConfigProvider, null, {
  default: () => h(NMessageProvider, null, { default: () => h(PricePlanPanel, { candidateId: 'c1', writable: true }) }),
}) }), { attachTo: document.body })

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  calls.pricing.mockResolvedValue(structuredClone(plan))
  calls.savePricing.mockResolvedValue({ ...structuredClone(plan), version: 3 })
})
afterEach(() => { vi.unstubAllGlobals() })

it('一份商品优惠同时计算不同 SKU 的上货价和阶段毛利', async () => {
  const wrapper = mountPlan()
  await flushPromises()
  expect(calls.pricing).toHaveBeenCalledWith('c1')
  expect(wrapper.text()).toContain('常规售价')
  expect(wrapper.text()).toContain('上货价')
  expect(wrapper.text()).toContain('¥40.00')
  expect(wrapper.text()).toContain('¥48.00')
  const visibleStages = wrapper.findAll<HTMLInputElement>('.stage-grid input[aria-label$="名称"]')
  expect(visibleStages.map(input => input.element.value)).toEqual(['前期', '后期'])
  expect(wrapper.find('.pricing-plan .n-select').exists()).toBe(false)
  const [white, black] = wrapper.findAll('.profit-table tbody tr')
  for (const row of [white, black]) expect(row.findAll('td')[4].text()).toBe('前期后期')
  expect(white.findAll('td')[6].findAll('.profit-line').map(line => line.text())).toEqual(['¥0.00', '¥5.00'])
  expect(black.findAll('td')[6].findAll('.profit-line').map(line => line.text())).toEqual(['-¥1.00', '¥4.00'])
  expect(wrapper.text()).toContain('1 个 SKU 有阶段毛利为负')
  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', {
    captureVersion: plan.captureVersion, expectedVersion: 2, discountZhe: '5.00', stages: plan.stages, skuPrices: [],
  })
  wrapper.unmount()
})

it('增加与删除指定阶段会更新每个 SKU 的利润行，保存时只提交改过的价格', async () => {
  let index = 0
  vi.stubGlobal('crypto', { randomUUID: () => `stage-${++index}` })
  const wrapper = mountPlan()
  await flushPromises()
  for (let i = 0; i < 4; i += 1) {
    await wrapper.findAll('button').find(button => button.text() === '添加阶段')!.trigger('click')
  }
  expect(wrapper.findAll('.stage-grid .stage-card')).toHaveLength(6)
  expect(wrapper.findAll('.profit-table tbody tr')[0].findAll('td')[4].findAll('.profit-line')).toHaveLength(6)
  await wrapper.get('button[aria-label="删除阶段 2"]').trigger('click')
  expect(wrapper.findAll('.stage-grid .stage-card')).toHaveLength(5)
  expect(wrapper.findAll('.profit-table tbody tr')[1].findAll('td')[4].text()).not.toContain('后期')
  const gift = wrapper.findAllComponents(NInputNumber)
    .find(input => input.props('inputProps')?.['aria-label'] === '阶段 5 新人礼金')
  gift!.vm.$emit('update:value', 3)
  const normal = wrapper.findAllComponents(NInputNumber)
    .find(input => input.props('inputProps')?.['aria-label'] === '白色常规售价')
  normal!.vm.$emit('update:value', 30)
  await flushPromises()
  expect(wrapper.text()).toContain('¥60.00')
  expect(wrapper.findAll('.profit-table tbody tr')[0].findAll('td')[6].findAll('.profit-line').at(-1)?.text()).toBe('¥17.00')
  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', expect.objectContaining({
    skuPrices: [{ skuId: 's1', normalPrice: '30.00' }],
    stages: [
      plan.stages[0],
      { id: 'stage-1', name: '阶段 3', gift: '0.00' },
      { id: 'stage-2', name: '阶段 4', gift: '0.00' },
      { id: 'stage-3', name: '阶段 5', gift: '0.00' },
      { id: 'stage-4', name: '阶段 6', gift: '3.00' },
    ],
  }))
  wrapper.unmount()
})

it('运费未知时预估利润标注未计运费，运费确认后显示含运费结果', async () => {
  const sku = { ...plan.skus[0], supplierCost: null, supplierGoodsCost: '10.00' }
  calls.pricing.mockResolvedValue({ ...structuredClone(plan), skus: [sku] })
  calls.savePricing.mockResolvedValue({ ...structuredClone(plan), version: 3,
    skus: [{ ...sku, normalPrice: '30.00', listingPrice: '60.00', supplierCost: '12.00' }] })
  const wrapper = mountPlan()
  await flushPromises()
  let row = wrapper.find('.profit-table tbody tr')
  expect(row.findAll('td')[1].text()).toBe('¥10.00（未计运费）')
  expect(row.findAll('td')[6].findAll('.profit-line').map(line => line.text()))
    .toEqual(['¥0.00（未计运费）', '¥5.00（未计运费）'])
  expect(row.findAll('td')[7].findAll('.profit-line').map(line => line.text()))
    .toEqual(['0.00%（未计运费）', '33.33%（未计运费）'])
  const normal = wrapper.findAllComponents(NInputNumber)
    .find(input => input.props('inputProps')?.['aria-label'] === '白色常规售价')
  normal!.vm.$emit('update:value', 30)
  await flushPromises()
  expect(wrapper.find('.profit-table tbody tr').findAll('td')[6].findAll('.profit-line')[0].text())
    .toBe('¥10.00（未计运费）')

  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  row = wrapper.find('.profit-table tbody tr')
  expect(row.findAll('td')[1].text()).toBe('¥12.00（含运费）')
  expect(row.findAll('td')[6].findAll('.profit-line').map(line => line.text())).toEqual(['¥8.00', '¥13.00'])
  wrapper.unmount()
})

it('没有新人礼金时按常规售价预估，货款也未知时保持空白', async () => {
  calls.pricing.mockResolvedValue({ ...structuredClone(plan), stages: [], skus: [
    { ...plan.skus[0], supplierCost: null, supplierGoodsCost: '10.00' },
    { ...plan.skus[1], supplierCost: null, supplierGoodsCost: null },
  ] })
  const wrapper = mountPlan()
  await flushPromises()
  const [known, unknown] = wrapper.findAll('.profit-table tbody tr')
  expect(known.findAll('td')[6].text()).toBe('¥10.00（未计运费）')
  expect(unknown.findAll('td')[6].text()).toBe('—')
  wrapper.unmount()
})

it('已转入商品保留上货价，按新折扣预览常规售价，未知成本显示待确认', async () => {
  calls.pricing.mockResolvedValue({ ...plan, transferred: true,
    skus: [{ ...plan.skus[0], priceBasis: 'listing', supplierCost: null }] })
  const wrapper = mountPlan()
  await flushPromises()
  const inputs = wrapper.findAllComponents(NInputNumber)
  expect(inputs).toHaveLength(3)
  inputs.find(input => input.props('inputProps')?.['aria-label'] === '统一折扣')!.vm.$emit('update:value', 6)
  await flushPromises()
  expect(wrapper.text()).toContain('¥24.00')
  expect(wrapper.text()).toContain('¥40.00')
  expect(wrapper.text()).toContain('待确认')
  expect(wrapper.text()).not.toContain('33.33%')
  wrapper.unmount()
})
