import { request } from '@/api'

export type ProductState = 'on_sale' | 'offline' | 'forbidden' | 'draft'
export type ProductFilter = ProductState | 'warehouse'
export interface StoreShop {
  deviceId: string
  deviceName: string
  localShopId: string
  platformShopId: string
  shopName: string
  available: boolean
  reason: string | null
}
export interface StoreGroup { groupId: string; name: string; productCount: number }
export interface StoreProduct {
  platformShopId: string
  productId: string
  name: string
  imageUrl: string | null
  productUrl: string | null
  qualityScore: number | null
  publishTime: number | null
  state: ProductState
  groupId: string | null
  groupName: string | null
  fetchedAt: number
}
export interface StoreSync {
  syncId: string
  platformShopId: string
  deviceId: string
  state: 'queued' | 'running' | 'succeeded' | 'failed'
  errorCode: string | null
  createdAt: number
  updatedAt: number
}

export const storeProductsApi = {
  shops: () => request<{ shops: StoreShop[] }>('/api/v1/store-product-shops'),
  groups: () => request<{ groups: StoreGroup[] }>('/api/v1/store-product-groups'),
  createGroup: (name: string) => request<StoreGroup>('/api/v1/store-product-groups', {
    method: 'POST', body: JSON.stringify({ name }),
  }),
  renameGroup: (id: string, name: string) => request<StoreGroup>(`/api/v1/store-product-groups/${encodeURIComponent(id)}`, {
    method: 'PATCH', body: JSON.stringify({ name }),
  }),
  deleteGroup: (id: string) => request<void>(`/api/v1/store-product-groups/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  products: (shop: string, state: ProductFilter | null, groupId: string | null, offset: number, limit: number) => {
    const query = new URLSearchParams({ platformShopId: shop, offset: String(offset), limit: String(limit), includeData: 'false' })
    if (state) query.set('state', state)
    if (groupId) query.set('groupId', groupId)
    return request<{ items: StoreProduct[]; total: number }>(`/api/v1/store-products?${query}`)
  },
  move: (shop: string, product: string, groupId: string | null) =>
    request<void>(`/api/v1/store-products/${encodeURIComponent(shop)}/${encodeURIComponent(product)}/group`, {
      method: 'PATCH', body: JSON.stringify({ groupId }),
    }),
  moveMany: (shop: string, productIds: string[], groupId: string | null) =>
    request<{ updated: number }>('/api/v1/store-products/group', {
      method: 'PATCH', body: JSON.stringify({ platformShopId: shop, productIds, groupId }),
    }),
  start: (shop: StoreShop, requestKey: string) => request<StoreSync>('/api/v1/store-product-syncs', {
    method: 'POST', body: JSON.stringify({ deviceId: shop.deviceId, localShopId: shop.localShopId,
      platformShopId: shop.platformShopId, requestKey }),
  }),
  latest: (shop: string) => request<{ sync: StoreSync | null }>(
    `/api/v1/store-product-syncs?${new URLSearchParams({ platformShopId: shop })}`),
  sync: (id: string) => request<StoreSync>(`/api/v1/store-product-syncs/${encodeURIComponent(id)}`),
}
