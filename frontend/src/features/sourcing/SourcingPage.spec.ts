import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NDialogProvider, NMessageProvider } from 'naive-ui'
import { defineComponent, h, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import SourcingPage from './SourcingPage.vue'

const calls = vi.hoisted(() => ({ workspace: vi.fn(), product: vi.fn(), aiDraft: vi.fn(), addOffer: vi.fn(), editOffer: vi.fn(),
  deleteOffer: vi.fn(), addMatch: vi.fn(), editMatch: vi.fn(), selectMatch: vi.fn(), deleteMatch: vi.fn(), skuImage: vi.fn(),
  permissions: vi.fn(), capabilities: vi.fn(), submitCollection: vi.fn(), collectionStatus: vi.fn(), push: vi.fn() }))
vi.mock('vue-router', () => ({ useRoute: () => ({ params: { candidateId: 'candidate-1' } }),
  useRouter: () => ({ push: calls.push }) }))
vi.mock('@/api', () => ({ api: { permissions: calls.permissions, capabilities: calls.capabilities,
  submitCollection: calls.submitCollection, collectionStatus: calls.collectionStatus } }))
vi.mock('./api', () => ({ sourcingApi: { workspace: calls.workspace, product: calls.product, aiDraft: calls.aiDraft, addOffer: calls.addOffer,
  editOffer: calls.editOffer, deleteOffer: calls.deleteOffer, addMatch: calls.addMatch, editMatch: calls.editMatch,
  selectMatch: calls.selectMatch, deleteMatch: calls.deleteMatch, skuImage: calls.skuImage } }))

const source = { offerId: 'offer-1', candidateId: 'candidate-1', platform: 'pinduoduo',
  url: 'https://pdd.example.test/item', title: '拼多多货源', createdAt: 1, updatedAt: 1 }
const view = { candidate: { candidateId: 'candidate-1', productId: '123456789', categoryPath: ['厨房'],
  groupId: 'g1', sourceStatus: 'pending', collection: null }, offers: [source], matches: [],
  previousSource: { status: 'pending', reference: null, note: null } }
const product = { productLibraryId: 'manual:12345678', title: '收纳盒', imageUrl: null, skus: [
  { skuId: 'sku-1', name: '白色两只装', price: '20.00', imageUrl: 'https://example.test/a.jpg', imageIndex: null },
  { skuId: 'sku-2', name: '黑色两只装', price: null, imageUrl: null, imageIndex: null },
], skuImages: [{ imageUrl: 'https://example.test/a.jpg', imageIndex: null }] }
function mountPage(props = {}) {
  const App = defineComponent({ render: () => h(NConfigProvider, null, { default: () => h(NDialogProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SourcingPage, props) }),
  }) }) })
  return mount(App, { attachTo: document.body })
}
beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  calls.permissions.mockResolvedValue({ items: ['candidate.read', 'candidate.source', 'collection.read', 'collection.submit']
    .map(id => ({ id, canGrant: true })) })
  calls.capabilities.mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: true })
  calls.workspace.mockResolvedValue(structuredClone(view))
  calls.product.mockResolvedValue({ state: 'available', product: structuredClone(product) })
  calls.aiDraft.mockResolvedValue(null)
  calls.addOffer.mockResolvedValue(source)
  calls.addMatch.mockResolvedValue({})
})

it('弹窗复用父页面的权限和能力，不重复读取', async () => {
  const wrapper = mountPage({ embedded: true, candidateId: 'candidate-1',
    initialPermissions: ['candidate.read', 'candidate.source', 'collection.read'],
    initialCapabilities: { selectionExecution: false, centralSchedule: false, collector: true } })
  await flushPromises()
  expect(calls.permissions).not.toHaveBeenCalled()
  expect(calls.capabilities).not.toHaveBeenCalled()
  expect(calls.workspace).toHaveBeenCalledExactlyOnceWith('candidate-1')
  expect(calls.product).toHaveBeenCalledExactlyOnceWith('candidate-1')
  expect(calls.aiDraft).toHaveBeenCalledExactlyOnceWith('candidate-1')
  expect(wrapper.text()).not.toContain('返回候选池')
  wrapper.unmount()
})

it('在原 SKU 表中显示 AI 草稿的匹配状态和代发价格', async () => {
  calls.aiDraft.mockResolvedValue({ captureVersion: 'a'.repeat(64), stale: false, updatedAt: 1,
    offerUrl: 'https://detail.1688.com/offer/123456789.html', ready: false, skus: [
      { skuId: 'sku-1', status: 'matched', supplierSkuId: 'source-1', supplierSpec: '白×2', unitPrice: '8.50', salePrice: '20.00', shipping: null, reason: '' },
      { skuId: 'sku-2', status: 'not_found', supplierSkuId: null, supplierSpec: null, unitPrice: null, salePrice: null, shipping: null, reason: '没有对应规格' },
    ] })
  const wrapper = mountPage()
  await flushPromises()
  expect(wrapper.text()).toContain('AI 匹配')
  expect(wrapper.text()).toContain('已匹配')
  expect(wrapper.text()).toContain('白×2')
  expect(wrapper.text()).toContain('代发 ¥8.50')
  expect(wrapper.text()).toContain('售价 ¥20.00')
  expect(wrapper.text()).toContain('未找到')
  expect(wrapper.text()).toContain('没有对应规格')
  expect(wrapper.find('a[href="https://detail.1688.com/offer/123456789.html"]').exists()).toBe(true)
  expect(calls.submitCollection).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('采集资料变化时不把旧草稿显示成已匹配', async () => {
  calls.aiDraft.mockResolvedValue({ captureVersion: 'a'.repeat(64), stale: true, updatedAt: 1,
    offerUrl: 'https://detail.1688.com/offer/123456789.html', ready: true, skus: [
      { skuId: 'sku-1', status: 'matched', supplierSkuId: 'source-1', supplierSpec: '白×2', unitPrice: '8.50', salePrice: '20.00', shipping: null, reason: '' },
    ] })
  const wrapper = mountPage()
  await flushPromises()
  expect(wrapper.text()).toContain('采集资料已变化')
  expect(wrapper.text()).not.toContain('已匹配')
  wrapper.unmount()
})

it('切换商品后旧请求不能覆盖当前 AI 匹配', async () => {
  let finishOld: (value: unknown) => void = () => {}
  const oldRequest = new Promise(resolve => { finishOld = resolve })
  const draft = (reason: string) => ({ captureVersion: 'a'.repeat(64), stale: false, updatedAt: 1,
    offerUrl: 'https://detail.1688.com/offer/123456789.html', ready: false, skus: [
      { skuId: 'sku-1', status: 'not_found', supplierSkuId: null, supplierSpec: null,
        unitPrice: null, salePrice: null, shipping: null, reason },
    ] })
  calls.aiDraft.mockImplementation((id: string) => id === 'candidate-1' ? oldRequest : Promise.resolve(draft('当前商品')))
  const selected = ref('candidate-1')
  const App = defineComponent({ render: () => h(NConfigProvider, null, { default: () => h(NDialogProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SourcingPage, { candidateId: selected.value }) }),
  }) }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  selected.value = 'candidate-2'
  await flushPromises()
  expect(wrapper.text()).toContain('当前商品')
  finishOld(draft('旧商品'))
  await flushPromises()
  expect(wrapper.text()).toContain('当前商品')
  expect(wrapper.text()).not.toContain('旧商品')
  wrapper.unmount()
})

it('没有采集读取权限时不请求 AI 草稿', async () => {
  const wrapper = mountPage({ candidateId: 'candidate-1', initialPermissions: ['candidate.read'],
    initialCapabilities: { selectionExecution: false, centralSchedule: false, collector: false } })
  await flushPromises()
  expect(calls.aiDraft).not.toHaveBeenCalled()
  expect(wrapper.text()).not.toContain('AI 匹配')
  wrapper.unmount()
})

it('为具体 SKU 保存货源规格，价格和数量', async () => {
  const wrapper = mountPage()
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '对应货源')!.trigger('click')
  await flushPromises()
  const formInput = (label: string) => [...document.querySelectorAll<HTMLElement>('.n-dialog .n-form-item')]
    .find(item => item.textContent?.includes(label))!.querySelector<HTMLInputElement>('input')!
  const set = (input: HTMLInputElement, value: string) => { input.value = value; input.dispatchEvent(new Event('input', { bubbles: true })) }
  set(formInput('货源规格'), '白色两只装')
  set(formInput('货源单价'), '12.50')
  await flushPromises()
  ;[...document.querySelectorAll<HTMLButtonElement>('.n-dialog button')].find(button => button.textContent?.trim() === '保存')!.click()
  await flushPromises()
  expect(calls.addMatch).toHaveBeenCalledWith('candidate-1', 'offer-1', {
    libraryProductId: 'manual:12345678', skuId: 'sku-1', sourceSpec: '白色两只装',
    unitPrice: '12.50', quantity: 1, shipping: null,
  })
  wrapper.unmount()
})
afterEach(() => { vi.unstubAllGlobals(); document.body.innerHTML = '' })

it('显示商品 SKU 和货源链接，读取页面不会提交采集', async () => {
  const wrapper = mountPage()
  await flushPromises()
  expect(wrapper.text()).toContain('白色两只装')
  expect(wrapper.text()).toContain('拼多多货源')
  expect(wrapper.text()).toContain('规格图片')
  expect(wrapper.find('a[href="https://pdd.example.test/item"]').attributes('target')).toBe('_blank')
  expect(wrapper.text()).toContain('待匹配')
  expect(calls.submitCollection).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('商品库不可用时仍可先保存货源链接', async () => {
  calls.product.mockRejectedValue(new Error('商品库暂时无法连接'))
  const wrapper = mountPage()
  await flushPromises()
  expect(wrapper.text()).toContain('商品库暂时无法连接')
  await wrapper.findAll('button').find(button => button.text() === '添加货源')!.trigger('click')
  await flushPromises()
  const input = document.querySelector<HTMLInputElement>('input[placeholder="https://..."]')!
  input.value = 'https://pdd.example.test/new'
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()
  const save = [...document.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent?.trim() === '保存')!
  save.click()
  await flushPromises()
  expect(calls.addOffer).toHaveBeenCalledWith('candidate-1', { platform: 'pinduoduo', url: 'https://pdd.example.test/new', title: '' })
  expect(calls.submitCollection).not.toHaveBeenCalled()
  wrapper.unmount()
})
