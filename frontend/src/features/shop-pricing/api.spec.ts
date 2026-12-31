import { afterEach, describe, expect, it, vi } from 'vitest'
import { initialTerms, shopPricing, type Shop } from './api'

const shop: Shop = { platformShopId: '10001234', shopName: '测试店', terms: null, offers: [], available: true, version: 3 }
function reply(status: number, body: unknown) {
  const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status }))
  vi.stubGlobal('fetch', fetcher)
  return fetcher
}

describe('店铺定价与优惠', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('只设五折时，额外的空优惠行不会影响试算和保存', async () => {
    const terms = { ...initialTerms(), coefficient: '0.6', markup: '1', reserve: '3', discountZhe: '5' }
    const draft = { ...terms, offers: [{ type: '', content: '' }, { type: '　 ', content: ' ' }] }
    const preview = reply(200, { targetPrice: '39.00', price: '78.00' })
    await shopPricing.preview(draft, '20', '1')
    expect(JSON.parse(preview.mock.calls[0][1].body)).toEqual({ terms, goodsCost: '20', shipping: '1' })
    const save = reply(200, { shops: [shop] })
    await shopPricing.save(shop, draft)
    expect(JSON.parse(save.mock.calls[0][1].body).terms).toEqual(terms)
    expect(draft.offers).toHaveLength(2)
  })

  it.each([
    [{ type: '新人礼金', content: '' }, 'content', '第 4 行优惠内容'],
    [{ type: '', content: '5 元' }, 'type', '第 4 行优惠类型'],
  ] as const)('只跳过空白行，保留半填行并按原位置提示 %s', async (partial, field, expected) => {
    const filled = { type: '商品优惠券', content: '2 元' }
    const blank = { type: '', content: '' }
    const terms = { ...initialTerms(), offers: [blank, filled, blank, partial] }
    const fetcher = reply(422, { detail: [{ loc: ['body', 'terms', 'offers', 1, field] }] })
    await expect(shopPricing.save(shop, terms)).rejects.toThrow(expected)
    expect(JSON.parse(fetcher.mock.calls[0][1].body).terms.offers).toEqual([filled, partial])
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('保存失败时给出具体行号和所有问题，不显示后台回显的表单', async () => {
    const fetcher = reply(422, { detail: [
      { loc: ['body', 'terms', 'offers', 1, 'content'], input: '只在表单中可见' },
      { loc: ['body', 'terms', 'coefficient'], input: '' },
    ] })
    const terms = initialTerms()
    const error = await shopPricing.save(shop, terms).catch(e => e)
    expect(error.status).toBe(422)
    expect(error.message).toContain('第 2 行优惠内容')
    expect(error.message).toContain('定价系数')
    expect(error.message).not.toContain('只在表单中可见')
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(terms).toEqual(initialTerms())
  })

  it.each([
    [['body', 'terms', 'reserve'], '', '预留运费'],
    [['body', 'terms', 'markup'], '', '固定加价'],
    [['body', 'terms', 'discountZhe'], '', '商品折扣'],
    [['body', 'terms', 'offers', 0, 'type'], '', '第 1 行优惠类型'],
    [['body', 'terms'], 'Value error, 商品折扣在定价区填写一次即可', '重复的商品折扣'],
    [['body', 'terms'], 'Value error, 请检查公式的括号和运算符', '定价公式'],
    [['body', 'shipping'], '', '实际运费'],
    [['body', 'goodsCost'], '', '货款'],
    [['body', 'private'], '任意内部错误', '填写格式'],
  ])('试算和保存共用字段提示 %j', async (loc, msg, expected) => {
    reply(422, { detail: [{ loc, msg }] })
    await expect(shopPricing.preview(initialTerms(), '10', '0')).rejects.toThrow(expected)
  })

  it('保留版本冲突的原提示，不自动覆盖其他人的配置', async () => {
    const fetcher = reply(409, { detail: '店铺配置已更新，请刷新后核对' })
    await expect(shopPricing.save(shop, initialTerms())).rejects.toThrow('店铺配置已更新')
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('写入保留原店铺编号、版本及公式，清空仍需显式传 null', async () => {
    for (const terms of [initialTerms(), null]) {
      const fetcher = reply(200, { shops: [shop] })
      await shopPricing.save(shop, terms)
      const [, options] = fetcher.mock.calls[0]
      expect(options.method).toBe('PUT')
      expect(JSON.parse(options.body)).toEqual({ terms, shops: [{ platformShopId: shop.platformShopId, expectedVersion: 3 }] })
    }
  })
})
