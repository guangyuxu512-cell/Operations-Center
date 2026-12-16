import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NDialogProvider, NMessageProvider, NModal } from 'naive-ui'
import { defineComponent, h, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import DataTable from '@/shared/components/DataTable.vue'
import SourcingPage from './SourcingPage.vue'

const calls = vi.hoisted(() => ({ workspace: vi.fn(), product: vi.fn(), aiDraft: vi.fn(), addOffer: vi.fn(), editOffer: vi.fn(),
  deleteOffer: vi.fn(), addMatch: vi.fn(), editMatch: vi.fn(), selectMatch: vi.fn(), deleteMatch: vi.fn(), skuImage: vi.fn(),
  pricing: vi.fn(), savePricing: vi.fn(), transfer: vi.fn(),
  permissions: vi.fn(), capabilities: vi.fn(), submitCollection: vi.fn(), collectionStatus: vi.fn(), push: vi.fn() }))
vi.mock('vue-router', () => ({ useRoute: () => ({ params: { candidateId: 'candidate-1' } }),
  useRouter: () => ({ push: calls.push }) }))
vi.mock('@/api', () => ({ api: { permissions: calls.permissions, capabilities: calls.capabilities,
  submitCollection: calls.submitCollection, collectionStatus: calls.collectionStatus } }))
vi.mock('./api', () => ({ sourcingApi: { workspace: calls.workspace, product: calls.product, aiDraft: calls.aiDraft, addOffer: calls.addOffer,
  editOffer: calls.editOffer, deleteOffer: calls.deleteOffer, addMatch: calls.addMatch, editMatch: calls.editMatch,
  selectMatch: calls.selectMatch, deleteMatch: calls.deleteMatch, skuImage: calls.skuImage,
  pricing: calls.pricing, savePricing: calls.savePricing, transfer: calls.transfer } }))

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

it('在同一弹窗打开整件商品的定价，显示全部 SKU 和原上货价', async () => {
  const version = 'a'.repeat(64)
  calls.product.mockResolvedValue({ state:'available', product:{ ...product, captureVersion:version,
    skus:product.skus.map((sku, index) => ({ ...sku, merchantCode:`SYCF00000${index+1}` })) } })
  calls.aiDraft.mockResolvedValue({ captureVersion:version, stale:false, ready:true, updatedAt:1, offerUrl:null,
    skus:product.skus.map((sku, index) => ({ skuId:sku.skuId, status:'matched', supplierSkuId:'source',
      supplierSpec:'白色', unitPrice:'8.50', salePrice:index === 0 ? '20.00' : '25.00', shipping:null, reason:'' })) })
  calls.pricing.mockResolvedValue({ status:'not_configured', candidateId:'candidate-1',
    captureVersion:version, version:0, discountZhe:null, stages:[], transferred:false, transferPending:false,
    skus:product.skus.map((sku, index) => ({ skuId:sku.skuId, name:sku.name, merchantCode:`SYCF00000${index+1}`,
      priceBasis:'listing', matched:true, normalPrice:null, supplierCost:null, listingPrice:index === 0 ? '20.00' : '25.00' })) })
  const wrapper = mountPage({ embedded:true, candidateId:'candidate-1' })
  await flushPromises()
  expect(wrapper.findAll('button').filter(button => button.text() === '上货价')).toHaveLength(0)
  await wrapper.findAll('button').find(button => button.text() === '商品定价')!.trigger('click')
  await flushPromises()
  expect(wrapper.get('button[aria-label="查看完整 SKU 编码 SYCF000001"]').text()).toBe('SYCF000001')
  expect(wrapper.text()).toContain('黑色两只装')
  expect(wrapper.text()).toContain('SKU 利润')
  expect(wrapper.text()).toContain('上货价')
  expect(wrapper.text()).toContain('¥20.00')
  expect(wrapper.find('.offers-panel').exists()).toBe(false)
  expect(wrapper.find('.n-split').exists()).toBe(false)
  expect(calls.pricing).toHaveBeenCalledExactlyOnceWith('candidate-1')
  expect(wrapper.get('.pricing-plan').text()).toContain('¥25.00')
  await wrapper.findAll('button').find(button => button.text() === '返回货源匹配')!.trigger('click')
  await flushPromises()
  expect(wrapper.find('.offers-panel').exists()).toBe(true)
  wrapper.unmount()
})

it('长 SKU 编码不撑高表格，点击可查看并复制原始编码', async () => {
  const code = 'SY95E825710ACFFEF7D247A9417244D13A'
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
  calls.product.mockResolvedValue({ state:'available', product:{ ...product,
    skus:[{ ...product.skus[0], merchantCode:code }, product.skus[1]] } })
  const wrapper = mountPage({ embedded:true, candidateId:'candidate-1' })
  await flushPromises()
  const trigger = wrapper.get(`button[aria-label="查看完整 SKU 编码 ${code}"]`)
  expect(trigger.text()).toBe('SY95E825…D13A')
  expect(trigger.attributes('title')).toBe(code)
  await trigger.trigger('click')
  await flushPromises()
  expect(document.body.textContent).toContain(code)
  const copy = [...document.querySelectorAll<HTMLButtonElement>('.n-popover button')]
    .find(button => button.textContent?.trim() === '复制')!
  copy.click()
  await flushPromises()
  expect(writeText).toHaveBeenCalledExactlyOnceWith(code)
  wrapper.unmount()
  Reflect.deleteProperty(navigator, 'clipboard')
})

it('货源匹配页可对缺主图的原生已采集商品请求重采', async () => {
  calls.capabilities.mockResolvedValue({ collector: true, collectorNative: true })
  calls.workspace.mockResolvedValue({ ...view, candidate: { ...view.candidate, collection: {
    taskId: 'task', state: 'completed', relayMode: 'native', itemStatus: 'saved', missingFields: ['mainImages'],
  } } })
  const wrapper = mountPage({ embedded: true, candidateId: 'candidate-1' })
  await flushPromises()
  expect(wrapper.text()).toContain('缺主图')
  await wrapper.findAll('button').find(b => b.text() === '重新采集')!.trigger('click')
  await flushPromises()
  expect(calls.submitCollection).toHaveBeenCalledExactlyOnceWith('candidate-1', true)
  wrapper.unmount()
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

it('在原 SKU 表中显示 AI 草稿的匹配状态和未核实价格', async () => {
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
  expect(wrapper.text()).toContain('参考 ¥8.50')
  expect(wrapper.text()).toContain('上货 ¥20.00')
  expect(wrapper.text()).toContain('未找到')
  expect(wrapper.text()).toContain('没有对应规格')
  expect(wrapper.find('a[href="https://detail.1688.com/offer/123456789.html"]').exists()).toBe(true)
  expect(calls.submitCollection).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('显示多个带评分的货源，可针对 SKU 查看和选用备选', async () => {
  const second = { ...source, offerId: 'offer-2', title: '1688 货源', platform: '1688', aiScore: 94 }
  const first = { ...source, aiScore: 98 }
  const match = { matchId:'match-1', offerId:'offer-1', libraryProductId:'manual:12345678', skuId:'sku-1',
    skuName:'白色两只装', sourceSpec:'白色', unitPrice:'8.50', quantity:1, shipping:null, goodsCost:'8.50',
    totalCost:null, priceRecordedAt:1, selected:true, supplierSkuId:'source-1', aiScore:98, priceSource:'dropship_selector',
    supplierSkuImageUrl:'https://img.alicdn.com/supplier-a.jpg' }
  calls.workspace.mockResolvedValue({ ...view, offers:[first, second], matches:[
    match, { ...match, matchId:'match-2', offerId:'offer-2', selected:false, sourceSpec:'白色两件', aiScore:91,
      supplierSkuImageUrl:'https://img.alicdn.com/supplier-b.jpg' },
  ] })
  calls.product.mockResolvedValue({ state:'available', product:{ ...product, skus:[
    { ...product.skus[0], merchantCode:'SY123' }, product.skus[1],
  ] } })
  calls.aiDraft.mockResolvedValue({ captureVersion:'a'.repeat(64), stale:false, updatedAt:1, offerUrl:null,
    ready:true, skus:[{ skuId:'sku-1', status:'matched', supplierSkuId:'source-1', supplierSpec:'白色',
      unitPrice:'8.50', salePrice:'20.00', shipping:null, reason:'' }] })
  calls.selectMatch.mockResolvedValue({})
  const wrapper = mountPage({ embedded:true, candidateId:'candidate-1' })
  await flushPromises()
  expect(wrapper.text()).toContain('SY123')
  expect(wrapper.text()).toContain('AI 98 分')
  expect(wrapper.text()).toContain('AI 94 分')
  expect(wrapper.text()).toContain('代发 ¥8.50')
  const selectedImage = wrapper.get('img[alt="货源 SKU 图片"]')
  expect(selectedImage.attributes('src')).toBe('https://img.alicdn.com/supplier-a.jpg')
  expect(selectedImage.attributes('referrerpolicy')).toBe('no-referrer')
  await selectedImage.trigger('click')
  await flushPromises()
  expect(document.querySelector<HTMLImageElement>('.n-image-preview')?.getAttribute('referrerpolicy')).toBe('no-referrer')
  await wrapper.findAll('button').find(button => button.text() === '备选 1')!.trigger('click')
  await flushPromises()
  expect(wrapper.findAllComponents(NModal).find(modal => String(modal.props('title')).startsWith('SKU 备选货源'))?.props('closeOnEsc')).toBe(false)
  const alternativesTable = wrapper.findAllComponents(DataTable).find(table => table.props('data')?.[0]?.matchId === 'match-1')!
  const columns = alternativesTable.props('columns')!
  expect(columns.at(-1)).toMatchObject({ key: 'actions', fixed: 'right' })
  expect(alternativesTable.props('scrollX')).toBe(columns.reduce((total, column) => total + Number(column.width), 0))
  expect(document.body.textContent).toContain('白色两件')
  expect(document.body.textContent).toContain('91 分')
  const alternatives = [...document.querySelectorAll<HTMLImageElement>('.alternatives-modal img[alt="货源 SKU 图片"]')]
  expect(alternatives.map(image => image.getAttribute('src')).sort()).toEqual([
    'https://img.alicdn.com/supplier-a.jpg', 'https://img.alicdn.com/supplier-b.jpg',
  ])
  ;[...document.querySelectorAll<HTMLButtonElement>('.alternatives-modal button')]
    .find(button => button.textContent?.trim() === '选用')!.click()
  await flushPromises()
  expect(calls.selectMatch).toHaveBeenCalledWith('candidate-1', 'match-2', true)
  wrapper.unmount()
})

it('多个长标题货源保留完整名称并显示 SKU 对应表', async () => {
  const title = '不粘平底炒锅加厚带盖家用燃气电磁炉通用'.repeat(4)
  calls.workspace.mockResolvedValue({ ...view, offers: Array.from({ length: 8 }, (_, i) => ({
    ...source, offerId: 'offer-' + i, title: title + i, aiScore: 95,
  })) })
  const wrapper = mountPage({ embedded: true, candidateId: 'candidate-1' })
  await flushPromises()
  const links = wrapper.findAll('.offer-card__title')
  expect(links.length).toBe(8)
  expect(links[0].attributes('title')).toBe(title + '0')
  expect(wrapper.text()).toContain('SKU 对应明细')
  expect(wrapper.text()).toContain('白色两只装')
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

it('为具体 SKU 保存货源规格、价格和手填运费', async () => {
  const wrapper = mountPage()
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '对应货源')!.trigger('click')
  await flushPromises()
  const formInput = (label: string) => [...document.querySelectorAll<HTMLElement>('.n-dialog .n-form-item')]
    .find(item => item.textContent?.includes(label))!.querySelector<HTMLInputElement>('input')!
  const set = (input: HTMLInputElement, value: string) => { input.value = value; input.dispatchEvent(new Event('input', { bubbles: true })) }
  set(formInput('货源规格'), '白色两只装')
  set(formInput('货源单价'), '12.50')
  set(formInput('运费（元）'), '3.50')
  await flushPromises()
  ;[...document.querySelectorAll<HTMLButtonElement>('.n-dialog button')].find(button => button.textContent?.trim() === '保存')!.click()
  await flushPromises()
  expect(calls.addMatch).toHaveBeenCalledWith('candidate-1', 'offer-1', {
    libraryProductId: 'manual:12345678', skuId: 'sku-1', sourceSpec: '白色两只装',
    unitPrice: '12.50', quantity: 1, shipping: '3.50',
  })
  wrapper.unmount()
})
afterEach(() => { vi.unstubAllGlobals(); document.body.innerHTML = '' })

it('显示商品 SKU 和货源链接，读取页面不会提交采集', async () => {
  const wrapper = mountPage()
  await flushPromises()
  expect(wrapper.text()).toContain('白色两只装')
  expect(wrapper.text()).toContain('拼多多货源')
  expect(wrapper.text()).not.toContain('规格图片')
  expect(wrapper.findAll('.sku-image').length).toBeGreaterThanOrEqual(2)
  expect(wrapper.find('a[href="https://pdd.example.test/item"]').attributes('target')).toBe('_blank')
  expect(wrapper.text()).toContain('待匹配')
  expect(calls.submitCollection).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('货源和 SKU 图片及放大预览不向图片服务器发送页面来源', async () => {
  const imageUrl = 'https://cbu01.alicdn.com/img/offer.jpg'
  calls.workspace.mockResolvedValue({ ...view, offers: [{ ...source, platform: '1688', imageUrl }] })
  calls.product.mockResolvedValue({ state: 'available', product: { ...product, imageUrl } })
  const wrapper = mountPage({ embedded: true, candidateId: 'candidate-1' })
  await flushPromises()

  const offerImage = wrapper.get('.offer-card img')
  expect(offerImage.attributes('referrerpolicy')).toBe('no-referrer')
  expect(wrapper.get('.overview img').attributes('referrerpolicy')).toBe('no-referrer')
  expect(wrapper.get('.sku-image img').attributes('referrerpolicy')).toBe('no-referrer')

  await offerImage.trigger('click')
  await flushPromises()
  expect(document.querySelector<HTMLImageElement>('.n-image-preview')?.getAttribute('referrerpolicy')).toBe('no-referrer')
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
