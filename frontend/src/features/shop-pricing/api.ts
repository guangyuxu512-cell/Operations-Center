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
export const shopPricing = {
  list: () => request<{ shops: Shop[]; canEdit: boolean }>(endpoint),
  preview: (terms: Terms, goodsCost: string, shipping: string) =>
    request<{ targetPrice: string; price: string }>(endpoint + '/preview', {
      method: 'POST', body: JSON.stringify({ terms, goodsCost, shipping }),
    }, pricingMessage),
  save: (shop: Shop, terms: Terms | null) => request<{ shops: Shop[] }>(endpoint, {
    method: 'PUT', body: JSON.stringify({ terms,
      shops: [{ platformShopId: shop.platformShopId, expectedVersion: shop.version }] }),
  }, pricingMessage),
}
