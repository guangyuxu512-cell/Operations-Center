import { mount, flushPromises } from '@vue/test-utils'
import { NConfigProvider, NDatePicker, NMessageProvider, NModal, NPagination, NSelect } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import DataTable from '@/shared/components/DataTable.vue'
import SelectionPage from './SelectionPage.vue'

const calls = vi.hoisted(() => ({
  createGroup: vi.fn(),
  groups: vi.fn(),
  selectionRuns: vi.fn(),
  selectionRun: vi.fn(),
  requestBasic: vi.fn(),
  submitCollection: vi.fn(),
  collectionStatus: vi.fn(),
  collectionCapture: vi.fn(),
  candidates: vi.fn(),
  deleteCandidate: vi.fn(),
  deleteStrategy: vi.fn(),
  strategies: vi.fn(),
  selectionShops: vi.fn(),
  updateStrategy: vi.fn(),
  permissions: vi.fn(),
  capabilities: vi.fn(),
  routerPush: vi.fn(),
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: calls.routerPush }) }))
vi.mock('@/features/sourcing/SourcingPage.vue', async () => {
  const { defineComponent, h } = await import('vue')
  return { default: defineComponent({
    name: 'SourcingPageStub',
    props: ['candidateId', 'embedded', 'initialPermissions', 'initialCapabilities'],
    emits: ['candidate-update'],
    setup(props, { emit }) {
      return () => h('button', { 'data-test': 'update-source', onClick: () => emit('candidate-update', {
        candidateId: props.candidateId, productId: '123', categoryPath: [], groupId: 'g1',
        sourceStatus: 'pending', sourcing: { offerCount: 1, selectedCount: 0 },
      }) }, '模拟更新')
    },
  }) }
})

vi.mock('@/api', () => ({
  api: {
    permissions: calls.permissions,
    groups: calls.groups,
    candidates: calls.candidates,
    deleteCandidate: calls.deleteCandidate,
    deleteStrategy: calls.deleteStrategy,
    capabilities: calls.capabilities,
    strategies: calls.strategies,
    selectionShops: calls.selectionShops,
    updateStrategy: calls.updateStrategy,
    createGroup: calls.createGroup,
    selectionRuns: calls.selectionRuns,
    selectionRun: calls.selectionRun,
    requestBasic: calls.requestBasic,
    submitCollection: calls.submitCollection,
    collectionStatus: calls.collectionStatus,
    collectionCapture: calls.collectionCapture,
  },
}))

beforeEach(() => {
  calls.permissions.mockResolvedValue({ items: [{ id: 'group.read', canGrant: true }, { id: 'group.create', canGrant: true }, { id: 'selection.read', canGrant: true }] })
  calls.capabilities.mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: false })
  calls.candidates.mockResolvedValue({ items: [], total: 0 })
  calls.deleteCandidate.mockResolvedValue(undefined)
  calls.deleteStrategy.mockResolvedValue(undefined)
  calls.strategies.mockResolvedValue({ items: [] })
  calls.selectionShops.mockResolvedValue({ shops: [] })
  calls.submitCollection.mockResolvedValue({ candidateId: 'c1', state: 'queued' })
  calls.collectionStatus.mockResolvedValue({ candidateId: 'c1', state: 'queued', taskId: 'task', itemStatus: 'queued' })
  calls.collectionCapture.mockResolvedValue({ product: { productId: '123', title: '测试商品',
    mainImages: ['https://example.test/main.jpg'], detailImages: ['https://example.test/detail.jpg'],
    skus: [{ skuId: 'sku-1', image: null, specs: [{ name: '颜色', value: '蓝色' }], price: '10.00', stock: 999 }] } })
  calls.groups.mockResolvedValue({ groups: [] })
  calls.createGroup.mockResolvedValue({})
  calls.selectionRuns.mockResolvedValue({ items: [{ runId: 'run-1', strategyId: 'strategy-1',
    strategyName: '测试策略', state: 'succeeded', errorCode: null, createdAt: 1 }] })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})

it.each([
  { tab: '获取记录', permission: 'selection.read', load: 'selectionRuns' as const },
  { tab: '选品策略', permission: 'strategy.read', load: 'strategies' as const },
])('提前切换到 $tab 后权限就绪时仍加载列表', async ({ tab, permission, load }) => {
  let resolvePermissions!: (value: { items: { id: string; canGrant: boolean }[] }) => void
  calls.permissions.mockImplementationOnce(() => new Promise(resolve => { resolvePermissions = resolve }))
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await wrapper.findAll('button').find(button => button.text() === tab)!.trigger('click')
  expect(calls[load]).not.toHaveBeenCalled()
  resolvePermissions({ items: [{ id: permission, canGrant: true }] })
  await flushPromises()
  expect(calls[load]).toHaveBeenCalledTimes(1)
  wrapper.unmount()
})

it.each([
  { state: 'succeeded', errorVisible: false },
  { state: 'failed', errorVisible: true },
])('结果为 $state 时按最终状态显示请求错误和实际日期', async ({ state, errorVisible }) => {
  calls.selectionRun.mockResolvedValue({ runId: 'run-1', strategyId: 'strategy-1', state,
    errorCode: null, createdAt: 1, items: [], actualDateRange: {
      beginDate: '2026/11/13 00:00:00', endDate: '2026/11/19 00:00:00',
    }, errorDetails: [{ operation: 'rank', code: 'PLATFORM_BUSINESS_REJECTED', platformCode: 621000704 }] })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '获取记录')!.trigger('click')
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '查看')!.trigger('click')
  await flushPromises()
  expect(document.body.textContent).toContain('数据日期：2026/11/13 至 2026/11/19')
  expect(document.body.textContent?.includes('平台拒绝请求')).toBe(errorVisible)
  wrapper.unmount()
})

it('结果预览图片且不展示或触发受限制的基础信息', async () => {
  calls.permissions.mockResolvedValue({ items: [
    { id: 'selection.read', canGrant: true }, { id: 'selection.run', canGrant: true },
  ] })
  const items = ['101','102','103'].map(productId => ({ productId, rank: 1, categoryPath: ['厨房'],
    rankData: { product_info: { image_url: `https://example.test/${productId}.png` } },
    basicState: 'success', basicData: { first_on_shelf_time:'2026-01-01', bad_comment_rate:{value:{value:0.001,unit:4}} } }))
  const run = { runId:'run-1', strategyId:'strategy-1', state:'succeeded', errorCode:null, createdAt:1, items }
  calls.selectionRun.mockResolvedValue(run)
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '获取记录')!.trigger('click')
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '查看')!.trigger('click')
  await flushPromises()
  expect(document.querySelector('img[src="https://example.test/101.png"]')).not.toBeNull()
  expect(document.body.textContent).not.toContain('上架时间')
  expect(document.body.textContent).not.toContain('差评率')
  expect(document.body.textContent).not.toContain('获取基础信息')
  expect(calls.requestBasic).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('选品结果按页读取', async () => {
  const item = (productId: string) => ({ productId, rank: 1, categoryPath: [],
    rankData: null, basicState: 'not_requested', basicData: null })
  calls.selectionRun.mockImplementation(async (_id: string, offset: number, limit: number) => ({
    runId:'run-1', strategyId:'strategy-1', state:'succeeded', errorCode:null, createdAt:1,
    items: [item(offset === 0 ? '10001' : offset === 20 ? '10021' : '500001')],
    itemsTotal:500001, itemsOffset:offset, itemsLimit:limit,
  }))
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '获取记录')!.trigger('click')
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '查看')!.trigger('click')
  await flushPromises()
  expect(calls.selectionRun).toHaveBeenLastCalledWith('run-1', 0, 20)
  const pagination = wrapper.findAllComponents(NPagination).find(component => component.props('itemCount') === 500001)!
  pagination.vm.$emit('update:page', 2)
  await flushPromises()
  expect(calls.selectionRun).toHaveBeenLastCalledWith('run-1', 20, 20)
  expect(document.body.textContent).toContain('10021')
  pagination.vm.$emit('update:page', 25001)
  await flushPromises()
  expect(calls.selectionRun).toHaveBeenLastCalledWith('run-1', 500000, 20)
  expect(document.body.textContent).toContain('500001')
  wrapper.unmount()
})

afterEach(() => {
  document.body.innerHTML = ''
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

it('默认显示全部，按榜单日期筛选时回到首页并清除选中项', async () => {
  calls.permissions.mockResolvedValue({ items: [{ id: 'candidate.read', canGrant: true }, { id: 'candidate.move', canGrant: true }] })
  calls.candidates.mockResolvedValue({ items: [{ candidateId: 'c1', productId: '123', categoryPath: [],
    groupId: 'g1', sourceStatus: 'pending', selectedAt: 1795449600 }], total: 41 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(calls.candidates).toHaveBeenLastCalledWith(null, 0, 20, null)
  const table = wrapper.findComponent(DataTable)
  table.vm.$emit('update:checkedRowKeys', ['c1'])
  wrapper.findComponent(NPagination).vm.$emit('update:page', 2)
  await flushPromises()
  expect(calls.candidates).toHaveBeenLastCalledWith(null, 20, 20, null)
  wrapper.findComponent(NDatePicker).vm.$emit('update:formattedValue', '2026-11-24')
  await flushPromises()
  expect(calls.candidates).toHaveBeenLastCalledWith(null, 0, 20, '2026-11-24')
  expect(table.props('checkedRowKeys')).toEqual([])
  wrapper.findComponent(NDatePicker).vm.$emit('update:formattedValue', null)
  await flushPromises()
  expect(calls.candidates).toHaveBeenLastCalledWith(null, 0, 20, null)
  expect(wrapper.text()).toContain('榜单日期')
  expect(wrapper.text()).not.toContain('入池日期')
  wrapper.unmount()
})

it('快速切换日期时，较早的请求不能覆盖当前日期的结果', async () => {
  let finishOld!: (value: unknown) => void
  calls.permissions.mockResolvedValue({ items: [{ id: 'candidate.read', canGrant: true }] })
  calls.candidates.mockImplementation((_group, _offset, _limit, date) => {
    if (date === '2026-11-23') return new Promise(resolve => { finishOld = resolve })
    if (date === '2026-11-24') return Promise.resolve({ items: [
      { candidateId:'new', productId:'123456789', categoryPath:[], groupId:'g1', sourceStatus:'pending' },
    ], total:1 })
    return Promise.resolve({ items: [], total: 0 })
  })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const picker = wrapper.findComponent(NDatePicker)
  picker.vm.$emit('update:formattedValue', '2026-11-23')
  await flushPromises()
  picker.vm.$emit('update:formattedValue', '2026-11-24')
  await flushPromises()
  finishOld({ items: [{ candidateId:'old', productId:'999999999', categoryPath:[], groupId:'g1', sourceStatus:'pending' }], total:1 })
  await flushPromises()
  expect(wrapper.text()).toContain('123456789')
  expect(wrapper.text()).not.toContain('999999999')
  wrapper.unmount()
})

it('打开分组筛选时显示其他地方新建的分组并保留当前筛选', async () => {
  const original = { groupId: 'g1', name: '待找货源', purpose: 'sourcing', productCount: 1 }
  const added = { groupId: 'g2', name: '去重代表品队列', purpose: 'custom', productCount: 3 }
  calls.groups.mockResolvedValueOnce({ groups: [original] }).mockResolvedValue({ groups: [original, added] })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const select = wrapper.findComponent(NSelect)
  select.vm.$emit('update:value', 'g1')
  await flushPromises()
  expect(select.props('value')).toBe('g1')
  expect(select.props('options')?.map(option => option.label)).not.toContain(added.name)
  select.vm.$emit('update:show', true)
  await flushPromises()
  expect(select.props('options')?.map(option => option.label)).toContain(added.name)
  expect(select.props('value')).toBe('g1')
  expect(calls.candidates).toHaveBeenLastCalledWith('g1', 0, 20, null)
  wrapper.unmount()
})

it('分组刷新失败时保留现有筛选和分组', async () => {
  const original = { groupId: 'g1', name: '待找货源', purpose: 'sourcing', productCount: 1 }
  calls.groups.mockResolvedValueOnce({ groups: [original] }).mockRejectedValueOnce(new Error('网络暂不可用'))
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const select = wrapper.findComponent(NSelect)
  select.vm.$emit('update:value', 'g1')
  await flushPromises()
  select.vm.$emit('update:show', true)
  await flushPromises()
  expect(select.props('value')).toBe('g1')
  expect(select.props('options')?.map(option => option.label)).toContain(original.name)
  expect(calls.candidates).toHaveBeenLastCalledWith('g1', 0, 20, null)
  wrapper.unmount()
})

it('较早的刷新结果不会覆盖新建后的分组列表', async () => {
  const original = { groupId: 'g1', name: '待找货源', purpose: 'sourcing', productCount: 1 }
  const added = { groupId: 'g2', name: '去重代表品队列', purpose: 'custom', productCount: 3 }
  let resolveOlder!: (value: { groups: typeof original[] }) => void
  calls.groups.mockResolvedValueOnce({ groups: [original] })
    .mockImplementationOnce(() => new Promise(resolve => { resolveOlder = resolve }))
    .mockResolvedValue({ groups: [original, added] })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const select = wrapper.findComponent(NSelect)
  select.vm.$emit('update:show', true)
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '分组管理')!.trigger('click')
  await flushPromises()
  const input = document.querySelector<HTMLInputElement>('input[placeholder="分组名称"]')!
  input.value = added.name
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()
  Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '新增')!.click()
  await flushPromises()
  expect(select.props('options')?.map(option => option.label)).toContain(added.name)
  resolveOlder({ groups: [original] })
  await flushPromises()
  expect(select.props('options')?.map(option => option.label)).toContain(added.name)
  wrapper.unmount()
})

it('当前分组在其他地方删除后，自动切回全部并重新加载商品', async () => {
  const original = { groupId: 'g1', name: '待找货源', purpose: 'sourcing', productCount: 1 }
  calls.groups.mockResolvedValueOnce({ groups: [original] }).mockResolvedValue({ groups: [] })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const select = wrapper.findComponent(NSelect)
  select.vm.$emit('update:value', 'g1')
  await flushPromises()
  select.vm.$emit('update:show', true)
  await flushPromises()
  expect(select.props('value')).toBe('')
  expect(calls.candidates).toHaveBeenLastCalledWith(null, 0, 20, null)
  wrapper.unmount()
})

it('定时刷新会发现外部新建的分组', async () => {
  const original = { groupId: 'g1', name: '待找货源', purpose: 'sourcing', productCount: 1 }
  const added = { groupId: 'g2', name: '去重代表品队列', purpose: 'custom', productCount: 3 }
  calls.groups.mockResolvedValueOnce({ groups: [original] }).mockResolvedValue({ groups: [original, added] })
  let refresh: (() => void) | undefined
  const interval = vi.spyOn(window, 'setInterval').mockImplementation(((callback: TimerHandler, delay?: number) => {
    if (delay === 30000 && typeof callback === 'function') refresh = callback as () => void
    return 1
  }) as typeof window.setInterval)
  const visible = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(refresh).toBeDefined()
  refresh!()
  await flushPromises()
  expect(wrapper.findComponent(NSelect).props('options')?.map(option => option.label)).toContain(added.name)
  wrapper.unmount()
  interval.mockRestore()
  visible.mockRestore()
})

it.each([false, true])('分组管理新增后保持打开，任务模板启用为 %s', async enabled => {
  if (enabled) calls.groups.mockResolvedValue({ groups: [], ledgerRules: [{ value: 'sourcing', label: '找货源' }] })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const open = wrapper.findAll('button').find(button => button.text() === '分组管理')
  expect(open).toBeDefined()
  await open!.trigger('click')
  await flushPromises()
  const input = document.querySelector<HTMLInputElement>('input[placeholder="分组名称"]')!
  input.value = '厨房好物'
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()
  const save = Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '新增')!
  if (enabled) {
    save.click()
    await flushPromises()
    expect(calls.createGroup).not.toHaveBeenCalled()
    const rule = wrapper.findAllComponents(NSelect).find(menu => menu.props('placeholder') === '选择任务模板或不登记')
    rule!.vm.$emit('update:value', 'sourcing')
    await flushPromises()
  }
  save.click()
  await flushPromises()
  expect(calls.createGroup).toHaveBeenCalledOnce()
  if (enabled) expect(calls.createGroup).toHaveBeenCalledWith('厨房好物', 'sourcing')
  else expect(calls.createGroup).toHaveBeenCalledWith('厨房好物')
  expect(wrapper.findAllComponents(NModal).find(modal => modal.props('title') === '分组管理')?.props('show')).toBe(true)
  wrapper.unmount()
})

it('货源匹配在弹窗中更新当前行，关闭后不重新加载候选列表', async () => {
  calls.permissions.mockResolvedValue({ items: [{ id: 'candidate.read', canGrant: true }] })
  calls.groups.mockResolvedValue({ groups: [{ groupId: 'g1', name: '找货源', purpose: 'sourcing', productCount: 1 }] })
  calls.candidates.mockResolvedValue({ items: [{ candidateId: 'c1', productId: '123', categoryPath: [],
    groupId: 'g1', sourceStatus: 'pending' }], total: 1 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(calls.candidates).toHaveBeenCalledTimes(1)
  await wrapper.findAll('button').find(button => button.text() === '货源匹配')!.trigger('click')
  await flushPromises()
  const sourcing = wrapper.findAllComponents(NModal).find(modal => modal.props('title') === '货源匹配')!
  expect(sourcing.props('show')).toBe(true)
  expect(sourcing.props('closeOnEsc')).toBe(false)
  expect(document.querySelector<HTMLButtonElement>('[data-test="update-source"]')).not.toBeNull()
  document.querySelector<HTMLButtonElement>('[data-test="update-source"]')!.click()
  await flushPromises()
  expect(wrapper.text()).toContain('匹配中')
  sourcing.vm.$emit('update:show', false)
  await flushPromises()
  expect(calls.candidates).toHaveBeenCalledTimes(1)
  expect(calls.routerPush).not.toHaveBeenCalled()
  wrapper.unmount()
})


it('候选池直接显示商品所属分组', async () => {
  let releaseGroups!: (value: unknown) => void
  calls.groups.mockImplementation(() => new Promise(resolve => { releaseGroups = resolve }))
  calls.candidates.mockResolvedValue({ items: [{ candidateId: 'c1', productId: '123', categoryPath: ['厨房'],
    groupId: 'g1', sourceStatus: 'pending' }], total: 1 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('所属分组')
  expect(wrapper.text()).toContain('123')
  releaseGroups({ groups: [{ groupId: 'g1', name: '找货源', purpose: 'sourcing', productCount: 1 }] })
  await flushPromises()
  expect(wrapper.text()).toContain('找货源')
  wrapper.unmount()
})

it('显示选品筛选条件、榜单日期和已入库商品入口', async () => {
  calls.permissions.mockResolvedValue({ items: [
    { id: 'candidate.read', canGrant: true }, { id: 'collection.read', canGrant: true },
  ] })
  calls.candidates.mockResolvedValue({ items: [{ candidateId: 'c1', productId: '123', categoryPath: [],
    groupId: 'g1', sourceStatus: 'pending', selectionContext: { selectionRunId: 'run-1', period: '7d',
      brand: 'unknown', priceMode: 'custom', priceAbove: '40', priceBelow: '60', source: 'selected',
      actualDateRange: { beginDate: '2026/11/17 00:00:00', endDate: '2026/11/23 00:00:00' } },
    collection: { candidateId:'c1', state:'completed', itemStatus:'saved', taskId:'t1', productLibraryId:'manual:12345678' },
  }, { candidateId: 'c2', productId: '456', categoryPath: [], groupId: 'g1', sourceStatus: 'pending',
    collection: { candidateId:'c2', state:'attention', itemStatus:'uncertain', taskId:'t2', productLibraryId:'manual:87654321' },
  }], total:2 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('非知名品牌 · ¥40–¥60')
  expect(wrapper.text()).toContain('近7天 · 2026/11/17 至 2026/11/23')
  expect(wrapper.text()).toContain('已入库')
  expect(wrapper.text()).toContain('结果待确认')
  const links = wrapper.findAll('a').filter(link => link.text() === '查看商品')
  expect(links).toHaveLength(1)
  expect(links[0]!.attributes('href')).toBe('https://pdc.mysiyuai.top/#/products?productId=manual%3A12345678')
  wrapper.unmount()
})

it('自动更新进行中的采集状态，更新失败不冒充最新结果', async () => {
  let tick: (() => void) | undefined
  const interval = vi.spyOn(window, 'setInterval').mockImplementation(((callback: TimerHandler, delay?: number) => {
    if (delay === 5000 && typeof callback === 'function') tick = callback as () => void
    return 123
  }) as typeof window.setInterval)
  const clear = vi.spyOn(window, 'clearInterval').mockImplementation(() => {})
  calls.permissions.mockResolvedValue({ items: [
    { id: 'candidate.read', canGrant: true }, { id: 'collection.read', canGrant: true },
  ] })
  calls.capabilities.mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: true })
  calls.candidates.mockResolvedValue({ items: [{ candidateId:'c1', productId:'123', categoryPath:[], groupId:'g1',
    sourceStatus:'pending', collection:{ candidateId:'c1', state:'running', taskId:'task', itemStatus:'collecting', productLibraryId:null },
  }], total:1 })
  calls.collectionStatus.mockRejectedValueOnce(new Error('temporary')).mockResolvedValueOnce({ candidateId:'c1',
    state:'completed', taskId:'task', itemStatus:'saved', productLibraryId:'manual:12345678' })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(tick).toBeDefined()
  tick!()
  await flushPromises()
  expect(wrapper.text()).toContain('状态待更新')
  tick!()
  await flushPromises()
  expect(wrapper.text()).toContain('已入库')
  expect(wrapper.findAll('a').some(link => link.text() === '查看商品')).toBe(true)
  expect(calls.collectionStatus).toHaveBeenCalledTimes(2)
  wrapper.unmount()
  interval.mockRestore()
  clear.mockRestore()
})

it('各分组无需先确认货源，只有显式点击才提交采集', async () => {
  calls.permissions.mockResolvedValue({ items: [
    { id: 'candidate.read', canGrant: true }, { id: 'collection.submit', canGrant: true },
  ] })
  calls.capabilities.mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: true })
  calls.groups.mockResolvedValue({ groups: [
    { groupId: 'ready', name: '待采集', purpose: 'ready', productCount: 2 },
    { groupId: 'sourcing', name: '找货源', purpose: 'sourcing', productCount: 1 },
  ] })
  calls.candidates.mockResolvedValue({ items: [
    { candidateId: 'c1', productId: '123', categoryPath: [], groupId: 'ready', sourceStatus: 'pending' },
    { candidateId: 'c2', productId: '456', categoryPath: [], groupId: 'ready', sourceStatus: 'rejected' },
    { candidateId: 'c3', productId: '789', categoryPath: [], groupId: 'sourcing', sourceStatus: 'pending' },
  ], total: 3 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const actions = wrapper.findAll('button').filter(button => button.text() === '提交采集')
  expect(actions).toHaveLength(3)
  expect(calls.submitCollection).not.toHaveBeenCalled()
  await actions[2]!.trigger('click')
  await flushPromises()
  expect(calls.submitCollection).toHaveBeenCalledExactlyOnceWith('c3')
  wrapper.unmount()
})

it('原生采集按缺项筛选，批量重采只提交本页符合条件的商品', async () => {
  calls.permissions.mockResolvedValue({ items: ['candidate.read', 'collection.read', 'collection.submit']
    .map(id => ({ id, canGrant: true })) })
  calls.capabilities.mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: true, collectorNative: true })
  const rows = ['缺资料', '齐全', '排队'].map((id, i) => ({
    candidateId: id, productId: '1000' + i, groupId: 'g1', categoryPath: [],
    collection: { taskId: 't' + i, state: i === 2 ? 'queued' : 'completed', relayMode: 'native',
      itemStatus: i === 2 ? 'queued' : 'saved', missingFields: i === 1 ? [] : ['title', 'mainImages'] },
  }))
  calls.candidates.mockResolvedValue({ items: rows, total: rows.length })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('缺标题和主图')
  expect(wrapper.findAll('button').filter(b => b.text() === '重新采集')).toHaveLength(1)
  await wrapper.get('[aria-label="仅缺标题或主图"]').trigger('click')
  await flushPromises()
  expect(calls.candidates).toHaveBeenLastCalledWith(null, 0, 20, null, true)
  wrapper.findComponent(DataTable).vm.$emit('update:checkedRowKeys', [...rows.map(row => row.candidateId), '不在本页'])
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '重采所选（1）')!.trigger('click')
  await flushPromises()
  expect(calls.submitCollection).not.toHaveBeenCalled()
  Array.from(document.querySelectorAll('button')).find(b => b.textContent?.trim() === '确认重采')!.click()
  await flushPromises()
  expect(calls.submitCollection).toHaveBeenCalledExactlyOnceWith('缺资料', true)
  wrapper.unmount()
})

it('候选池保留图片，移除受限制的字段和按钮', async () => {
  calls.permissions.mockResolvedValue({ items: [
    { id: 'candidate.read', canGrant: true }, { id: 'selection.read', canGrant: true },
    { id: 'selection.run', canGrant: true },
  ] })
  calls.capabilities.mockResolvedValue({ selectionExecution: true, centralSchedule: false, collector: false })
  const candidate = { candidateId: 'c1', productId: '123', categoryPath: ['厨房'], groupId: 'g1',
    sourceStatus: 'pending', imageUrl: 'https://example.test/product.png', basicState: 'success', basicData: {
      first_on_shelf_time: '2026-01-01', bad_comment_rate: { value: { value: 0.001, unit: 4 } },
    } }
  calls.candidates.mockResolvedValue({ items: [candidate], total: 1 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(document.querySelector('img[src="https://example.test/product.png"]')?.getAttribute('referrerpolicy')).toBe('no-referrer')
  expect(wrapper.text()).not.toContain('上架时间')
  expect(wrapper.text()).not.toContain('差评率')
  expect(wrapper.text()).not.toContain('获取基础信息')
  expect(calls.requestBasic).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('删除候选商品需要确认并调用删除接口', async () => {
  calls.permissions.mockResolvedValue({ items: [{ id: 'candidate.delete', canGrant: true }] })
  calls.candidates.mockResolvedValue({ items: [{ candidateId: 'c1', productId: '123', categoryPath: [],
    groupId: 'g1', sourceStatus: 'pending' }], total: 1 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const remove = wrapper.findAll('button').find(button => button.text() === '删除' && !(button.element as HTMLButtonElement).disabled)
  expect(remove).toBeDefined()
  await remove!.trigger('click')
  await flushPromises()
  expect(calls.deleteCandidate).not.toHaveBeenCalled()
  const confirm = Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '确认')
  expect(confirm).toBeDefined()
  confirm!.click()
  await flushPromises()
  expect(calls.deleteCandidate).toHaveBeenCalledExactlyOnceWith('c1')
  wrapper.unmount()
})

it('运营中心采集资料可查看 SKU 和图片，缺失 SKU 图不补主图', async () => {
  calls.permissions.mockResolvedValue({ items: [{ id: 'candidate.read', canGrant: true }, { id: 'collection.read', canGrant: true }] })
  calls.capabilities.mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: true })
  calls.candidates.mockResolvedValue({ items: [{ candidateId: 'c1', productId: '123', categoryPath: [],
    groupId: 'g1', sourceStatus: 'pending', collection: { candidateId: 'c1', taskId: 'task', state: 'completed',
      itemStatus: 'saved', relayMode: 'native', captureAvailable: true, productLibraryId: null } }], total: 1 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  expect(wrapper.text()).toContain('已采集')
  const button = wrapper.findAll('button').find(item => item.text() === '查看采集')!
  await button.trigger('click'); await flushPromises()
  expect(calls.collectionCapture).toHaveBeenCalledWith('c1')
  expect(document.body.textContent).toContain('颜色：蓝色')
  expect(document.body.textContent).toContain('无图片')
  const image = document.querySelector<HTMLImageElement>('img[src="https://example.test/main.jpg"]')!
  expect(image.getAttribute('referrerpolicy')).toBe('no-referrer')
  image.click(); await flushPromises()
  expect(document.querySelector<HTMLImageElement>('.n-image-preview')?.getAttribute('referrerpolicy')).toBe('no-referrer')
  wrapper.unmount()
})

it('只有删除权限时仍可勾选并批量删除候选商品', async () => {
  calls.permissions.mockResolvedValue({ items: [{ id: 'candidate.delete', canGrant: true }] })
  calls.candidates.mockResolvedValue({ items: [
    { candidateId: 'c1', productId: '123', categoryPath: [], groupId: 'g1', sourceStatus: 'pending' },
    { candidateId: 'c2', productId: '456', categoryPath: [], groupId: 'g1', sourceStatus: 'pending' },
  ], total: 2 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const table = wrapper.findComponent(DataTable)
  const columns = table.props('columns') as Array<{ disabled?: () => boolean }>
  expect(columns[0]?.disabled?.()).toBe(false)
  table.vm.$emit('update:checkedRowKeys', ['c1', 'c2'])
  await flushPromises()
  const batch = wrapper.findAll('button').find(button => button.text() === '删除')!
  expect((batch.element as HTMLButtonElement).disabled).toBe(false)
  await batch.trigger('click')
  await flushPromises()
  const confirm = Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '确认')!
  confirm.click()
  await flushPromises()
  expect(calls.deleteCandidate).toHaveBeenCalledTimes(2)
  expect(calls.deleteCandidate).toHaveBeenCalledWith('c1')
  expect(calls.deleteCandidate).toHaveBeenCalledWith('c2')
  wrapper.unmount()
})

it('策略列表可以原位停用，不修改其他条件', async () => {
  calls.permissions.mockResolvedValue({ items: [
    { id: 'strategy.read', canGrant: true }, { id: 'strategy.write', canGrant: true },
    { id: 'selection.run', canGrant: true },
  ] })
  calls.capabilities.mockResolvedValue({ selectionExecution: true, centralSchedule: false, collector: false })
  const strategy = { strategyId: 's1', name: '测试策略', conditions: { platformShopId: 'shop-1', categoryIds: ['101'] }, enabled: true, version: 1 }
  calls.strategies.mockResolvedValue({ items: [strategy] })
  calls.selectionShops.mockResolvedValue({ shops: [{ platformShopId: 'shop-1', shopName: '测试店', available: true, reason: null }] })
  calls.updateStrategy.mockResolvedValue({ ...strategy, enabled: false, version: 2 })
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '选品策略')!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('测试店')
  await wrapper.findAll('button').find(button => button.text() === '停用')!.trigger('click')
  await flushPromises()
  expect(calls.updateStrategy).toHaveBeenCalledWith(strategy, strategy.name, strategy.conditions, false)
  expect(wrapper.findAll('button').some(button => button.text() === '启用')).toBe(true)
  wrapper.unmount()
})


it('删除需要确认，失败保留该策略，成功后只移除选中策略', async () => {
  calls.permissions.mockResolvedValue({ items: [
    { id: 'strategy.read', canGrant: true }, { id: 'strategy.write', canGrant: true },
  ] })
  calls.strategies.mockResolvedValue({ items: [
    { strategyId: 's1', name: '要删除的策略', conditions: {}, enabled: true, version: 1 },
    { strategyId: 's2', name: '另一条策略', conditions: {}, enabled: false, version: 1 },
  ] })
  calls.deleteStrategy.mockRejectedValueOnce(new Error('删除暂时失败'))
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '选品策略')!.trigger('click')
  await flushPromises()
  const row = () => wrapper.findAll('tr').find(item => item.text().includes('要删除的策略'))!
  const clickPopup = (label: string) =>
    Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === label)!.click()
  const openDelete = async () => {
    await row().findAll('button').find(button => button.text() === '删除')!.trigger('click')
    await flushPromises()
  }

  await openDelete()
  clickPopup('取消')
  await flushPromises()
  expect(calls.deleteStrategy).not.toHaveBeenCalled()
  await openDelete()
  clickPopup('确认删除')
  await flushPromises()
  expect(calls.deleteStrategy).toHaveBeenNthCalledWith(1, 's1')
  expect(row().exists()).toBe(true)
  clickPopup('确认删除')
  await flushPromises()
  expect(calls.deleteStrategy).toHaveBeenNthCalledWith(2, 's1')
  expect(wrapper.text()).not.toContain('要删除的策略')
  expect(wrapper.text()).toContain('另一条策略')
  expect(calls.updateStrategy).not.toHaveBeenCalled()
  wrapper.unmount()
})
