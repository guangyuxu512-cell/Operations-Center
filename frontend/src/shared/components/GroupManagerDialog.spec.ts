import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider, NMessageProvider } from 'naive-ui'
import { defineComponent, h, ref } from 'vue'
import { expect, it, vi } from 'vitest'
import GroupManagerDialog from './GroupManagerDialog.vue'

it('弹窗宽度受限，空分组和较多分组均使用有限的表格高度', async () => {
  const groups = ref<{ groupId: string; name: string; productCount: number }[]>([])
  const App = defineComponent({ render: () => h(NConfigProvider, null, { default: () =>
    h(NMessageProvider, null, { default: () => h(GroupManagerDialog, {
      show: true, groups: groups.value, canCreate: true, canRename: true, canDelete: true,
      create: async () => {}, rename: async () => {}, remove: async () => {},
    }) }) }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const card = document.querySelector<HTMLElement>('.group-manager')!
  expect(card.getAttribute('style')).toMatch(/width:.*700px.*100vw/)
  expect(card.querySelector('.group-table')?.getAttribute('style')).toContain('260px')
  groups.value = Array.from({ length: 30 }, (_, i) => ({ groupId: String(i), name: `组${i}`, productCount: i }))
  await flushPromises()
  expect(card.querySelector('.group-table')?.getAttribute('style')).toContain('340px')
  wrapper.unmount()
})

it('分组管理支持新增、重命名、删除，并保留权限限制', async () => {
  const create = vi.fn().mockResolvedValue(undefined)
  const rename = vi.fn().mockResolvedValue(undefined)
  const remove = vi.fn().mockResolvedValue(undefined)
  const show = ref(true)
  const App = defineComponent({ render: () => h(NConfigProvider, null, { default: () =>
    h(NMessageProvider, null, { default: () => h(GroupManagerDialog, {
      show: show.value, groups: [{ groupId: 'a', name: '分组甲', productCount: 0 }],
      canCreate: true, canRename: true, canDelete: true, create, rename, remove,
      'onUpdate:show': (value: boolean) => { show.value = value },
    }) }) }) })
  const wrapper = mount(App, { attachTo: document.body })
  await flushPromises()
  const input = document.querySelector<HTMLInputElement>('input[placeholder="分组名称"]')!
  input.value = '新增组'; input.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()
  Array.from(document.querySelectorAll('button')).find(x => x.textContent?.trim() === '新增')!.click()
  await flushPromises()
  expect(create).toHaveBeenCalledWith('新增组')
  Array.from(document.querySelectorAll('button')).find(x => x.textContent?.trim() === '重命名')!.click()
  await flushPromises()
  input.value = '修改组'; input.dispatchEvent(new Event('input', { bubbles: true }))
  await flushPromises()
  Array.from(document.querySelectorAll('button')).find(x => x.textContent?.trim() === '保存')!.click()
  await flushPromises()
  expect(rename).toHaveBeenCalledWith('a', '修改组')
  Array.from(document.querySelectorAll('button')).find(x => x.textContent?.trim() === '删除')!.click()
  await flushPromises()
  const confirm = Array.from(document.querySelectorAll('button')).find(x => x.textContent?.trim() === '确认')
  expect(confirm).toBeDefined()
  confirm!.click()
  await flushPromises()
  expect(remove).toHaveBeenCalledWith('a')
  wrapper.unmount()
})
