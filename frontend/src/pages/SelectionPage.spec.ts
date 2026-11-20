import { mount, flushPromises } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider, NModal } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import SelectionPage from './SelectionPage.vue'

const calls = vi.hoisted(() => ({
  createGroup: vi.fn(),
  groups: vi.fn(),
  selectionRuns: vi.fn(),
  selectionRun: vi.fn(),
}))

vi.mock('@/api', () => ({
  api: {
    permissions: vi.fn().mockResolvedValue({ items: [{ id: 'group.create', canGrant: true },
      { id: 'selection.read', canGrant: true }] }),
    groups: calls.groups,
    candidates: vi.fn().mockResolvedValue({ items: [], total: 0 }),
    capabilities: vi.fn().mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: false }),
    createGroup: calls.createGroup,
    selectionRuns: calls.selectionRuns,
    selectionRun: calls.selectionRun,
  },
}))

beforeEach(() => {
  calls.groups.mockResolvedValue({ groups: [] })
  calls.createGroup.mockResolvedValue({})
  calls.selectionRuns.mockResolvedValue({ items: [{ runId: 'run-1', strategyId: 'strategy-1',
    strategyName: '测试策略', state: 'succeeded', errorCode: null, createdAt: 1 }] })
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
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

afterEach(() => {
  document.body.innerHTML = ''
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

it('新建分组弹窗保存时调用接口并关闭', async () => {
  const App = defineComponent({ render: () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, { default: () => h(SelectionPage) }),
  }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const open = wrapper.findAll('button').find(button => button.text() === '新建分组')
  expect(open).toBeDefined()
  await open!.trigger('click')
  await flushPromises()
  const input = document.querySelector<HTMLInputElement>('input[placeholder="分组名称"]')!
  input.value = '厨房好物'
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()
  const save = Array.from(document.querySelectorAll('button')).find(button => button.textContent?.trim() === '保存')!
  save.click()
  await flushPromises()
  expect(calls.createGroup).toHaveBeenCalledOnce()
  expect(calls.createGroup).toHaveBeenCalledWith('厨房好物')
  expect(wrapper.findAllComponents(NModal)[0]?.props('show')).toBe(false)
  wrapper.unmount()
})
