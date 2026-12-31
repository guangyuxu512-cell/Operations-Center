import { request } from '@/api'
import { pricingMessage } from './validation'

export type Offer = { type: string; content: string }
export type Terms = {
  coefficient: string
  markup: string
  reserve: string
  discountZhe: string | null
  targetFormula: string
  listingFormula: string
  offers: Offer[]
}
export type Shop = {
  platformShopId: string
  shopName: string
  available: boolean
  terms: Terms | null
  offers: Offer[]
  version: number
}
export const initialTerms = (): Terms => ({
  coefficient: '1', markup: '0', reserve: '0', discountZhe: null, offers: [],
  targetFormula: '（货款 + 固定加价）÷ 定价系数 + 实际运费 + 预留运费',
  listingFormula: '成交价 ÷ 折扣',
})

const endpoint = '/api/v1/marketing/shop-pricing'

function submit<T>(path: string, method: 'POST' | 'PUT', terms: Terms | null, fields: object) {
  // Ignore untouched rows without changing the draft or its visible row numbers.
  const rows: number[] = []
  const offers = terms?.offers.filter(({ type, content }, index) => {
    if (!type.trim() && !content.trim()) return false
    rows.push(index)
    return true
  })
  const body = JSON.stringify({ ...fields, terms: terms && { ...terms, offers } })
  return request<T>(path, { method, body }, issues => pricingMessage(issues, rows))
}

export const shopPricing = {
  list: () => request<{ shops: Shop[]; canEdit: boolean }>(endpoint),
  preview: (terms: Terms, goodsCost: string, shipping: string) =>
    submit<{ targetPrice: string; price: string }>(endpoint + '/preview', 'POST', terms, { goodsCost, shipping }),
  save: (shop: Shop, terms: Terms | null) => submit<{ shops: Shop[] }>(endpoint, 'PUT', terms, {
    shops: [{ platformShopId: shop.platformShopId, expectedVersion: shop.version }],
  }),
}
