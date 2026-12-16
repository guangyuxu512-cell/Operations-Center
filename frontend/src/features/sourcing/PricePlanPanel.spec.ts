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
  for (const row of [white, black]) expect(row.findAll('td')[5].text()).toBe('前期后期')
  expect(white.findAll('td')[7].findAll('.profit-line').map(line => line.text())).toEqual(['-¥0.80', '¥3.80'])
  expect(black.findAll('td')[7].findAll('.profit-line').map(line => line.text())).toEqual(['-¥2.12', '¥2.48'])
  expect(wrapper.text()).toContain('2 个 SKU 有阶段毛利为负')
  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', {
    captureVersion: plan.captureVersion, expectedVersion: 2, discountZhe: '5.00', skuPrices: [],
    stages: [{ ...plan.stages[0], gift: '10' }, { ...plan.stages[1], gift: '5' }],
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
  expect(wrapper.findAll('.profit-table tbody tr')[0].findAll('td')[5].findAll('.profit-line')).toHaveLength(6)
  await wrapper.get('button[aria-label="删除阶段 2"]').trigger('click')
  expect(wrapper.findAll('.stage-grid .stage-card')).toHaveLength(5)
  expect(wrapper.findAll('.profit-table tbody tr')[1].findAll('td')[5].text()).not.toContain('后期')
  await wrapper.get('input[aria-label="阶段 5 新人礼金"]').setValue('3')
  const normal = wrapper.findAllComponents(NInputNumber)
    .find(input => input.props('inputProps')?.['aria-label'] === '白色常规售价')
  normal!.vm.$emit('update:value', 30)
  await flushPromises()
  expect(wrapper.text()).toContain('¥60.00')
  expect(wrapper.findAll('.profit-table tbody tr')[0].findAll('td')[7].findAll('.profit-line').at(-1)?.text()).toBe('¥14.84')
  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', expect.objectContaining({
    skuPrices: [{ skuId: 's1', normalPrice: '30.00' }],
    stages: [
      { ...plan.stages[0], gift: '10' },
      { id: 'stage-1', name: '阶段 3', gift: '0' },
      { id: 'stage-2', name: '阶段 4', gift: '0' },
      { id: 'stage-3', name: '阶段 5', gift: '0' },
      { id: 'stage-4', name: '阶段 6', gift: '3' },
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
  expect(row.findAll('td')[7].findAll('.profit-line').map(line => line.text()))
    .toEqual(['-¥0.80（未计运费）', '¥3.80（未计运费）'])
  expect(row.findAll('td')[8].findAll('.profit-line').map(line => line.text()))
    .toEqual(['-8.00%（未计运费）', '25.33%（未计运费）'])
  const normal = wrapper.findAllComponents(NInputNumber)
    .find(input => input.props('inputProps')?.['aria-label'] === '白色常规售价')
  normal!.vm.$emit('update:value', 30)
  await flushPromises()
  expect(wrapper.find('.profit-table tbody tr').findAll('td')[7].findAll('.profit-line')[0].text())
    .toBe('¥8.40（未计运费）')

  await wrapper.findAll('button').find(button => button.text() === '保存方案')!.trigger('click')
  await flushPromises()
  row = wrapper.find('.profit-table tbody tr')
  expect(row.findAll('td')[1].text()).toBe('¥12.00（含运费）')
  expect(row.findAll('td')[7].findAll('.profit-line').map(line => line.text())).toEqual(['¥6.40', '¥11.00'])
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
  expect(known.findAll('td')[7].text()).toBe('¥8.40（未计运费）')
  expect(unknown.findAll('td')[7].text()).toBe('—')
  wrapper.unmount()
})

it('已修正 SKU 显示预估退货运费并扣除平台费', async () => {
  calls.pricing.mockResolvedValue({ ...structuredClone(plan), transferred:true,
    stages:[{ id:'s1', name:'阶段一', gift:'6.00' }, { id:'s2', name:'阶段二', gift:'4.00' },
      { id:'s3', name:'阶段三', gift:'2.00' }],
    skus:[{ ...plan.skus[0], priceBasis:'listing', normalPrice:'23.64', listingPrice:'47.28',
      supplierGoodsCost:'11.50', supplierCost:'14.50', shipping:'3.00', shippingEstimated:true }] })
  const wrapper = mountPlan()
  await flushPromises()
  const cells = wrapper.find('.profit-table tbody tr').findAll('td')
  expect(cells[1].text()).toBe('¥14.50（含预估退货运费）')
  expect(cells[2].text()).toBe('¥3.00（预估）')
  expect(cells[3].text()).toBe('¥23.64')
  expect(cells[4].text()).toBe('¥47.28')
  expect(cells[6].findAll('.profit-line').map(line => line.text())).toEqual(['¥17.64', '¥19.64', '¥21.64'])
  expect(cells[7].findAll('.profit-line').map(line => line.text())).toEqual(['¥1.73', '¥3.57', '¥5.41'])
  expect(cells[8].findAll('.profit-line').map(line => line.text())).toEqual(['9.81%', '18.18%', '25.00%'])
  expect(wrapper.text()).toContain('已扣 8% 平台费')
  wrapper.unmount()
})

it('回滚后的旧版编辑使修正过期时提示重新核对', async () => {
  calls.pricing.mockResolvedValue({ ...structuredClone(plan), transferred:true,
    skus:[{ ...plan.skus[0], matched:false, normalPrice:null, listingPrice:null, supplierCost:null,
      pricingCorrectionStale:true }] })
  const wrapper = mountPlan()
  await flushPromises()
  expect(wrapper.text()).toContain('部分 SKU 的定价修正已过期')
  expect(wrapper.find('.profit-table tbody tr').findAll('td')[4].text()).toBe('—')
  wrapper.unmount()
})

it('已转入商品的历史小数不会被自动取整，全部改为整数后只提交优惠', async () => {
  calls.pricing.mockResolvedValue({ ...plan, transferred: true,
    stages: [{ ...plan.stages[0], gift: '5.75' }, { ...plan.stages[1], gift: '4.19' }] })
  const wrapper = mountPlan()
  await flushPromises()
  const [first, second] = wrapper.findAll<HTMLInputElement>('input[aria-label$="新人礼金"]')
  const save = wrapper.findAll('button').find(button => button.text() === '保存方案')!
  expect(first.element.value).toBe('5.75')
  expect(wrapper.text()).toContain('请填写非负整数')
  expect(wrapper.text()).toContain('¥14.25')
  await first.setValue('6')
  for (const value of ['4.19', '-1', '', '4.001', '10000000000']) {
    await second.setValue(value)
    await second.trigger('blur')
    expect(second.element.value).toBe(value)
    expect(save.element.disabled).toBe(true)
  }
  expect(calls.savePricing).not.toHaveBeenCalled()
  await second.setValue('4')
  expect(save.element.disabled).toBe(false)
  await save.trigger('click')
  await flushPromises()
  expect(calls.savePricing).toHaveBeenCalledWith('c1', {
    captureVersion: plan.captureVersion, expectedVersion: 2, discountZhe: '5.00', skuPrices: [],
    stages: [{ ...plan.stages[0], gift: '6' }, { ...plan.stages[1], gift: '4' }],
  })
  wrapper.unmount()
})

it('已转入商品保留上货价，按新折扣预览常规售价，未知成本显示待确认', async () => {
  calls.pricing.mockResolvedValue({ ...plan, transferred: true,
    skus: [{ ...plan.skus[0], priceBasis: 'listing', supplierCost: null }] })
  const wrapper = mountPlan()
  await flushPromises()
  const inputs = wrapper.findAllComponents(NInputNumber)
  expect(inputs).toHaveLength(1)
  inputs.find(input => input.props('inputProps')?.['aria-label'] === '统一折扣')!.vm.$emit('update:value', 6)
  await flushPromises()
  expect(wrapper.text()).toContain('¥24.00')
  expect(wrapper.text()).toContain('¥40.00')
  expect(wrapper.text()).toContain('待确认')
  expect(wrapper.text()).not.toContain('33.33%')
  wrapper.unmount()
})
