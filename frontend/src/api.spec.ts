import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError, requestBlob, setCredential } from './api'

describe('运营中心 API', () => {
  beforeEach(() => setCredential('test-only-fake-credential'))
  afterEach(() => { setCredential(''); vi.unstubAllGlobals() })

  it('查询指定日期时保留分组和分页，并使用授权头', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      items: [{ candidateId: 'one', productId: '1000000000000000001', categoryPath: ['家居'], groupId: 'g' }],
      total: 1, offset: 20, limit: 20,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetcher)
    const result = await api.candidates('g', 20, 20, '2026-11-24')
    expect(result.items[0]?.productId).toBe('1000000000000000001')
    const [url, options] = fetcher.mock.calls[0]
    expect(url).toBe('/operations/api/v1/candidates?today=false&offset=20&limit=20&groupId=g&rankingDate=2026-11-24')
    expect((options.headers as Headers).get('Authorization')).toMatch(/^Bearer /)
  })

  it('缺项筛选保留分组与日期，只有明确重采时发送 retry', async () => {
    const fetcher = vi.fn().mockImplementation(async () => new Response('{}'))
    vi.stubGlobal('fetch', fetcher)
    await api.candidates('g', 20, 20, '2026-12-16', true)
    expect(fetcher.mock.calls[0][0]).toContain('groupId=g&rankingDate=2026-12-16&captureIncomplete=true')
    await api.submitCollection('one')
    expect(fetcher.mock.calls[1][1].body).toBeUndefined()
    await api.submitCollection('one', true)
    expect(JSON.parse(fetcher.mock.calls[2][1].body)).toEqual({ retry: true })
  })

  it('清除日期时查询全部历史候选', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [], total: 0, offset: 0, limit: 20 }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetcher)
    await api.candidates(null, 0, 20, null)
    expect(fetcher.mock.calls[0][0]).toBe('/operations/api/v1/candidates?today=false&offset=0&limit=20')
  })

  it('未授权时通知页面退出，并保留可读错误', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: '访问未授权' }), {
      status: 401, headers: { 'Content-Type': 'application/json' },
    })))
    const listener = vi.fn()
    window.addEventListener('operations:unauthorized', listener)
    try {
      await expect(api.groups()).rejects.toThrow(ApiError)
      expect(listener).toHaveBeenCalledOnce()
    } finally { window.removeEventListener('operations:unauthorized', listener) }
  })

  it('商品 SKU 图片使用现有授权请求，不把凭据放到链接', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response('image-data', { status: 200, headers: { 'Content-Type': 'image/png' } }))
    vi.stubGlobal('fetch', fetcher)
    expect((await requestBlob('/api/v1/candidates/one/sourcing/product/images/7')).size).toBe(10)
    const [url, options] = fetcher.mock.calls[0]
    expect(url).toBe('/operations/api/v1/candidates/one/sourcing/product/images/7')
    expect((options.headers as Headers).get('Authorization')).toMatch(/^Bearer /)
    expect(url).not.toContain('credential')
  })
})
