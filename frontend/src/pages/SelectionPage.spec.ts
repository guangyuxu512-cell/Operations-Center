import { mount, flushPromises } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider, NModal } from 'naive-ui'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import SelectionPage from './SelectionPage.vue'

const calls = vi.hoisted(() => ({
  createGroup: vi.fn(),
  groups: vi.fn(),
}))

vi.mock('@/api', () => ({
  api: {
    permissions: vi.fn().mockResolvedValue({ items: [{ id: 'group.create', canGrant: true }] }),
    groups: calls.groups,
    candidates: vi.fn().mockResolvedValue({ items: [], total: 0 }),
    capabilities: vi.fn().mockResolvedValue({ selectionExecution: false, centralSchedule: false, collector: false }),
    createGroup: calls.createGroup,
  },
}))

beforeEach(() => {
  calls.groups.mockResolvedValue({ groups: [] })
  calls.createGroup.mockResolvedValue({})
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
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
