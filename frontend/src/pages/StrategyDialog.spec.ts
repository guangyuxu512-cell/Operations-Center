import { mount, flushPromises } from '@vue/test-utils'
import { NConfigProvider, NInput, NMessageProvider, NSelect, NSwitch, NTreeSelect } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import StrategyDialog from './StrategyDialog.vue'
import type { Group } from '@/api'

const calls = vi.hoisted(() => ({ requestCategories: vi.fn(), createStrategy: vi.fn() }))
vi.mock('@/api', () => ({ api: { requestCategories: calls.requestCategories, createStrategy: calls.createStrategy } }))

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  calls.requestCategories.mockResolvedValue({ queryId: 'q1', state: 'success', data: {
    industry_id: '7', industry_name: '行业', nodes: [{ category_id: '7', name: '行业', children: [
      { category_id: '101', name: '类目', children: [] },
    ] }],
  } })
  calls.createStrategy.mockResolvedValue({})
})
afterEach(() => { document.body.innerHTML = ''; vi.clearAllMocks(); vi.unstubAllGlobals() })

it('先选择映射店铺，再请求并保存该店铺的类目', async () => {
  const shops = [{ platformShopId: '123', shopName: '店铺 A', available: true, reason: null },
    { platformShopId: '456', shopName: '店铺 B', available: true, reason: null }]
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(StrategyDialog, {
      show: true, strategy: null, canLoad: true, shops, shopsLoading: false, shopsError: '',
    }) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(calls.requestCategories).not.toHaveBeenCalled()
  const select = wrapper.findAllComponents(NSelect).find(item => item.props('placeholder') === '选择 Worker 映射店铺')!
  select.vm.$emit('update:value', '456')
  await flushPromises()
  expect(calls.requestCategories).toHaveBeenCalledTimes(1)
  expect(calls.requestCategories).toHaveBeenCalledWith('456')
  wrapper.findComponent(NInput).vm.$emit('update:value', '测试策略')
  wrapper.findComponent(NTreeSelect).vm.$emit('update:value', '7/101')
  await flushPromises()
  const save = Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '保存')!
  save.click()
  await flushPromises()
  expect(calls.createStrategy).toHaveBeenCalledOnce()
  expect(calls.createStrategy.mock.calls[0][1]).toMatchObject({ platformShopId: '456', industryId: '7', categoryIds: ['101'] })
  wrapper.unmount()
})

it('平台拒绝时显示实际业务码，不把它误判为失效', async () => {
  calls.requestCategories.mockResolvedValue({ queryId: 'q2', state: 'failed', data: null,
    errorCode: 'PLATFORM_BUSINESS_REJECTED', platformCode: 100704 })
  const shops = [{ platformShopId: '123', shopName: '店铺 A', available: true, reason: null }]
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(StrategyDialog, {
      show: true, strategy: null, canLoad: true, shops, shopsLoading: false, shopsError: '',
    }) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  wrapper.findAllComponents(NSelect).find(item => item.props('placeholder') === '选择 Worker 映射店铺')!.vm.$emit('update:value', '123')
  await flushPromises()
  expect(document.body.textContent).toContain('平台拒绝请求（100704）')
  wrapper.unmount()
})

it('策略可以选择目标组并启用自动入池', async () => {
  const shops = [{ platformShopId: '123', shopName: '店铺 A', available: true, reason: null }]
  const groups: Group[] = [{ groupId:'ready', name:'待采集', purpose:'ready', productCount:0 },
    { groupId:'custom', name:'自定义组', purpose:'custom', productCount:0 }]
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(StrategyDialog, {
      show: true, strategy: null, canLoad: true, shops, groups, shopsLoading: false, shopsError: '',
    }) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  wrapper.findAllComponents(NSelect).find(item => item.props('placeholder') === '选择 Worker 映射店铺')!.vm.$emit('update:value', '123')
  await flushPromises()
  wrapper.findComponent(NInput).vm.$emit('update:value', '自动策略')
  wrapper.findComponent(NTreeSelect).vm.$emit('update:value', '7/101')
  wrapper.findAllComponents(NSelect).find(item => item.props('placeholder') === '待采集')!.vm.$emit('update:value', 'custom')
  wrapper.findAllComponents(NSwitch).at(-1)!.vm.$emit('update:value', true)
  await flushPromises()
  Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '保存')!.click()
  await flushPromises()
  expect(calls.createStrategy).toHaveBeenCalledOnce()
  expect(calls.createStrategy.mock.calls[0][3]).toBe('custom')
  expect(calls.createStrategy.mock.calls[0][4]).toBe(true)
  wrapper.unmount()
})


it('切换店铺后，旧请求不能覆盖新店铺的类目', async () => {
  let releaseFirst!: (value: unknown) => void
  calls.requestCategories.mockImplementation((shopId: string) => shopId === '123'
    ? new Promise(resolve => { releaseFirst = resolve })
    : Promise.resolve({ queryId: 'b', state: 'success', data: { industry_id: '8', industry_name: 'B行业',
      nodes: [{ category_id: '8', name: 'B行业', children: [{ category_id: '202', name: 'B类目', children: [] }] }] } }))
  const shops = [{ platformShopId: '123', shopName: '店铺 A', available: true, reason: null },
    { platformShopId: '456', shopName: '店铺 B', available: true, reason: null }]
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(StrategyDialog, {
      show: true, strategy: null, canLoad: true, shops, shopsLoading: false, shopsError: '',
    }) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const select = wrapper.findAllComponents(NSelect).find(item => item.props('placeholder') === '选择 Worker 映射店铺')!
  select.vm.$emit('update:value', '123')
  await flushPromises()
  select.vm.$emit('update:value', '456')
  await flushPromises()
  releaseFirst({ queryId: 'a', state: 'success', data: { industry_id: '7', industry_name: 'A行业',
    nodes: [{ category_id: '7', name: 'A行业', children: [{ category_id: '101', name: 'A类目', children: [] }] }] } })
  await flushPromises()
  const options = wrapper.findComponent(NTreeSelect).props('options') as { label: string }[]
  expect(options[0]?.label).toBe('B行业')
  wrapper.unmount()
})
