import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider, NModal, NSelect } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import DataTable from '@/shared/components/DataTable.vue'
import StoreProductsPage from './StoreProductsPage.vue'

const calls = vi.hoisted(() => ({ permissions: vi.fn(), shops: vi.fn(), groups: vi.fn(), products: vi.fn(),
  start: vi.fn(), latest: vi.fn(), sync: vi.fn(), move: vi.fn(), moveMany: vi.fn(), createGroup: vi.fn(),
  renameGroup: vi.fn(), deleteGroup: vi.fn() }))
vi.mock('@/api', () => ({ api: { permissions: calls.permissions } }))
vi.mock('@/features/store-products/api', () => ({ storeProductsApi: {
  shops: calls.shops, groups: calls.groups, products: calls.products, start: calls.start,
  latest: calls.latest, sync: calls.sync, move: calls.move, moveMany: calls.moveMany, createGroup: calls.createGroup,
  renameGroup: calls.renameGroup, deleteGroup: calls.deleteGroup,
} }))

const first = { deviceId: 'device-1', deviceName: '设备一', localShopId: 'local-a', platformShopId: '111', shopName: '第一家', available: true, reason: null }
const second = { deviceId: 'device-2', deviceName: '设备二', localShopId: 'local-b', platformShopId: '222', shopName: '第二家', available: true, reason: null }
const product = (shop: string, id: string) => ({ platformShopId: shop, productId: id, name: `商品${id}`,
  imageUrl: null, productUrl: 'https://fxg.jinritemai.com/item', state: 'on_sale', groupId: null, groupName: null, fetchedAt: 1 })

function render() {
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(StoreProductsPage) }),
  }) })
  return mount(App, { attachTo: document.body })
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  calls.permissions.mockResolvedValue({ items: ['store_product.read', 'store_product.sync', 'store_product.group']
    .map(id => ({ id, canGrant: true })) })
  calls.shops.mockResolvedValue({ shops: [first, second] })
  calls.groups.mockResolvedValue({ groups: [{ groupId: 'g1', name: '厨房', productCount: 0 }] })
  calls.products.mockResolvedValue({ items: [product('111', '123')], total: 1 })
  calls.latest.mockResolvedValue({ sync: null })
  calls.move.mockResolvedValue(undefined)
  calls.moveMany.mockResolvedValue({ updated: 1 })
  calls.start.mockResolvedValue({ syncId: 'sync-1', platformShopId: '111', state: 'running' })
})

it('多选商品后通过弹窗批量分组，切换店铺清除选择', async () => {
  const wrapper = render()
  await flushPromises()
  const table = wrapper.findComponent(DataTable)
  expect((table.props('columns') as { type?: string }[])[0].type).toBe('selection')
  table.vm.$emit('update:checkedRowKeys', ['on_sale:123'])
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text().startsWith('移动分组'))!.trigger('click')
  await flushPromises()
  const dialog = wrapper.findAllComponents(NModal).find(modal => modal.props('title') === '移动分组')!
  expect(dialog.props('show')).toBe(true)
  dialog.findComponent(NSelect).vm.$emit('update:value', 'g1')
  await flushPromises()
  const confirm = Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '确定')!
  confirm.click()
  await flushPromises()
  expect(calls.moveMany).toHaveBeenCalledWith('111', ['123'], 'g1')
  table.vm.$emit('update:checkedRowKeys', ['on_sale:123'])
  await flushPromises()
  wrapper.findAllComponents(NSelect)[0].vm.$emit('update:value', JSON.stringify([second.deviceId, second.localShopId]))
  await flushPromises()
  expect(table.props('checkedRowKeys')).toEqual([])
  wrapper.unmount()
})

it('复用填充式表格并按平台状态筛选', async () => {
  const wrapper = render()
  await flushPromises()
  expect(wrapper.findComponent(DataTable).props('viewport')).toBe('fill')
  expect(wrapper.text()).toContain('商品123')
  expect(calls.products).toHaveBeenCalledWith('111', null, null, 0, 20)
  await wrapper.findAll('button').find(button => button.text() === '仓库中')!.trigger('click')
  await flushPromises()
  expect(calls.products).toHaveBeenLastCalledWith('111', 'warehouse', null, 0, 20)
  expect(calls.start).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('展示平台返回的质量分和上架日期，缺失时不编造', async () => {
  calls.products.mockResolvedValue({ items: [
    { ...product('111', '123'), qualityScore: 92, publishTime: 1784101098 },
    { ...product('111', '456'), qualityScore: null, publishTime: null },
  ], total: 2 })
  const wrapper = render()
  await flushPromises()
  expect(wrapper.text()).toContain('质量分')
  expect(wrapper.text()).toContain('92分')
  expect(wrapper.text()).toContain('上架日期')
  expect(wrapper.text()).toContain('2026-07-15')
  expect(wrapper.text()).toContain('—')
  wrapper.unmount()
})

it('切换店铺后，旧店铺较晚返回的数据不能覆盖新列表', async () => {
  let resolveFirst!: (value: unknown) => void
  calls.products.mockImplementation((shop: string) => shop === '111'
    ? new Promise(resolve => { resolveFirst = resolve })
    : Promise.resolve({ items: [product('222', '456')], total: 1 }))
  const wrapper = render()
  await flushPromises()
  wrapper.findAllComponents(NSelect)[0].vm.$emit('update:value', JSON.stringify([second.deviceId, second.localShopId]))
  await flushPromises()
  expect(wrapper.text()).toContain('商品456')
  resolveFirst({ items: [product('111', '123')], total: 1 })
  await flushPromises()
  expect(wrapper.text()).toContain('商品456')
  expect(wrapper.text()).not.toContain('商品123')
  wrapper.unmount()
})

it('同步由用户触发，并可将商品移入自建分组', async () => {
  const wrapper = render()
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '同步商品')!.trigger('click')
  await flushPromises()
  expect(calls.start).toHaveBeenCalledTimes(1)
  expect(calls.start.mock.calls[0][0]).toEqual(first)
  expect(wrapper.text()).toContain('同步中')
  const selects = wrapper.findAllComponents(NSelect)
  selects[selects.length - 1].vm.$emit('update:value', 'g1')
  await flushPromises()
  expect(calls.move).toHaveBeenCalledWith('111', '123', 'g1')
  wrapper.unmount()
})
