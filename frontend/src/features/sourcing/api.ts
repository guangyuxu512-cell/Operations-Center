import { request, requestBlob, type Candidate } from '@/api'

export type SourcePlatform = 'pinduoduo' | '1688' | 'other'
export interface Offer {
  offerId: string
  candidateId: string
  platform: SourcePlatform
  url: string
  title: string
  aiScore?: number | null
  imageUrl?: string | null
  createdAt: number
  updatedAt: number
}
export interface SkuMatch {
  matchId: string
  offerId: string
  libraryProductId: string
  skuId: string
  merchantCode?: string | null
  skuName: string
  sourceSpec: string
  unitPrice: string | null
  quantity: number
  shipping: string | null
  goodsCost: string | null
  totalCost: string | null
  priceRecordedAt: number | null
  selected: boolean
  supplierSkuId?: string | null
  supplierSkuImageUrl?: string | null
  aiScore?: number | null
  reason?: string
  captureVersion?: string | null
  priceSource?: string | null
}
export interface SourceProduct {
  productLibraryId: string
  title: string
  imageUrl: string | null
  skus: { skuId: string; merchantCode?: string | null; name: string; price: string | null; imageUrl: string | null; imageIndex: number | null }[]
  skuImages: { imageUrl: string | null; imageIndex: number | null }[]
  captureVersion?: string
}
export interface Workspace {
  candidate: Candidate
  offers: Offer[]
  matches: SkuMatch[]
  previousSource: { status: string; reference: string | null; note: string | null }
}
export interface AiSkuDecision {
  skuId: string
  merchantCode?: string | null
  status: 'matched' | 'uncertain' | 'not_found'
  supplierSkuId: string | null
  supplierSkuImageUrl?: string | null
  supplierSpec: string | null
  unitPrice: string | null
  shipping: string | null
  salePrice: string | null
  reason: string
}
export interface AiSourcingDraft {
  captureVersion: string
  stale: boolean
  updatedAt: number
  offerUrl: string | null
  ready: boolean
  skus: AiSkuDecision[]
}
export interface PricingStage {
  id: string
  name: string
  gift: string
  buyerPrice: string
  grossProfit: string | null
  grossMarginPercent: string | null
}
export interface PricingPlan {
  status: 'not_configured' | 'configured' | 'stale'
  candidateId: string
  skuId: string
  merchantCode: string
  captureVersion: string
  version: number
  normalPrice?: string
  discountZhe?: string
  listingPrice?: string
  supplierCost?: string | null
  stages?: PricingStage[]
}
export interface PricingPlanInput {
  captureVersion: string
  expectedVersion: number
  normalPrice: string
  discountZhe: string
  stages: { id: string; name: string; gift: string }[]
}
export interface OfferInput { platform: SourcePlatform; url: string; title: string }
export interface MatchInput {
  libraryProductId: string
  skuId: string
  sourceSpec: string
  unitPrice: string | null
  quantity: number
  shipping: string | null
  supplierSkuId?: string | null
  aiScore?: number | null
  reason?: string
}
export type MatchEdit = Omit<MatchInput, 'libraryProductId' | 'skuId'>
const root = (candidateId: string) => `/api/v1/candidates/${encodeURIComponent(candidateId)}/sourcing`
const encoded = (value: string) => encodeURIComponent(value)

export const sourcingApi = {
  workspace: (candidateId: string) => request<Workspace>(root(candidateId)),
  product: (candidateId: string) => request<{ state: 'available' | 'not_found'; product: SourceProduct | null }>(`${root(candidateId)}/product`),
  aiDraft: (candidateId: string) => request<AiSourcingDraft | null>(`${root(candidateId)}/ai-draft`),
  pricing: (candidateId: string, skuId: string) =>
    request<PricingPlan>(`${root(candidateId)}/skus/${encoded(skuId)}/pricing-plan`),
  savePricing: (candidateId: string, skuId: string, data: PricingPlanInput) =>
    request<PricingPlan>(`${root(candidateId)}/skus/${encoded(skuId)}/pricing-plan`,
      { method: 'PUT', body: JSON.stringify(data) }),
  salePrice: (candidateId: string, skuId: string, captureVersion: string, salePrice: string | null) =>
    request<AiSourcingDraft>(`${root(candidateId)}/skus/${encoded(skuId)}/sale-price`,
      { method: 'PATCH', body: JSON.stringify({ captureVersion, salePrice }) }),
  transfer: (candidateId: string, groupId: string | null = null) =>
    request<{ status: string; productId: string }>(`${root(candidateId)}/transfer`,
      { method: 'POST', body: JSON.stringify({ groupId }) }),
  skuImage: (candidateId: string, position: number) => requestBlob(`${root(candidateId)}/product/images/${position}`),
  addOffer: (candidateId: string, data: OfferInput) => request<Offer>(`${root(candidateId)}/offers`, { method: 'POST', body: JSON.stringify(data) }),
  editOffer: (candidateId: string, offerId: string, data: OfferInput) => request<Offer>(`${root(candidateId)}/offers/${encoded(offerId)}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteOffer: (candidateId: string, offerId: string) => request<void>(`${root(candidateId)}/offers/${encoded(offerId)}`, { method: 'DELETE' }),
  addMatch: (candidateId: string, offerId: string, data: MatchInput) => request<SkuMatch>(`${root(candidateId)}/offers/${encoded(offerId)}/matches`, { method: 'POST', body: JSON.stringify(data) }),
  editMatch: (candidateId: string, matchId: string, data: MatchEdit) => request<SkuMatch>(`${root(candidateId)}/matches/${encoded(matchId)}`, { method: 'PUT', body: JSON.stringify(data) }),
  selectMatch: (candidateId: string, matchId: string, selected: boolean) => request<SkuMatch>(`${root(candidateId)}/matches/${encoded(matchId)}/selection`, { method: 'PATCH', body: JSON.stringify({ selected }) }),
  deleteMatch: (candidateId: string, matchId: string) => request<void>(`${root(candidateId)}/matches/${encoded(matchId)}`, { method: 'DELETE' }),
}
