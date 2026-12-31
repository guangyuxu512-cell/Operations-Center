export interface Group {
  groupId: string
  name: string
  purpose: 'sourcing' | 'ready' | 'custom'
  productCount: number
}

export type CandidateProcessingStatus = 'waiting_collection' | 'collection_queued' | 'collecting' | 'collection_failed' | 'collected'
  | 'waiting_sourcing' | 'sourcing_queued' | 'sourcing' | 'sourcing_failed' | 'ready_to_transfer' | 'transfer_pending' | 'transferred' | 'rejected'

export interface Candidate {
  candidateId: string
  productId: string
  categoryPath: string[]
  groupId: string
  sourceStatus: 'pending' | 'approved' | 'rejected'
  imageUrl?: string | null
  basicState?: 'not_requested' | 'pending' | 'success' | 'failed'
  basicData?: Record<string, unknown> | null
  basicErrorCode?: string | null
  selectionContext?: SelectionContext | null
  selectedAt?: number
  collection?: CollectionStatus | null
  captureTitle?: string | null
  sourcing?: { offerCount: number; selectedCount: number }
  processingStatus?: CandidateProcessingStatus
  processingErrorCode?: string | null
}

export interface SelectionContext {
  selectionRunId: string
  period: 'realtime' | '1d' | '7d' | '30d'
  brand: 'all' | 'known' | 'unknown'
  priceMode: 'all' | 'custom'
  priceAbove: string | null
  priceBelow: string | null
  actualDateRange: { beginDate: string; endDate: string } | null
  source: 'selected' | 'historical_match'
}

export interface CandidatePage {
  items: Candidate[]
  total: number
  offset: number
  limit: number
}

export interface Strategy {
  strategyId: string
  name: string
  conditions: Record<string, unknown>
  enabled: boolean
  version: number
  targetGroupId?: string | null
  autoWriteback?: boolean
}

export interface Capabilities {
  selectionExecution: boolean
  selectionAutoWriteback?: boolean
  centralSchedule: boolean
  collector: boolean
  collectorNative?: boolean
}

export interface StrategySchedule {
  schedule_id: string
  enabled: boolean
  kind: 'daily' | 'hourly'
  local_time: string | null
  interval_hours: number | null
  next_run_at: string | null
}

export interface ScheduleInput {
  enabled: boolean
  kind: 'daily' | 'hourly'
  local_time: string | null
  interval_hours: number | null
}

export interface SelectionShop {
  platformShopId: string
  shopName: string
  available: boolean
  reason: string | null
}

export interface CategoryNode {
  category_id: string
  name: string
  children: CategoryNode[]
}

export interface CategoryQuery {
  queryId: string
  state: string
  data: { nodes: CategoryNode[]; industry_id: string | null; industry_name: string | null } | null
  errorCode?: string | null
  platformCode?: string | number | null
}

export interface SelectionRun {
  runId: string
  strategyId: string | null
  strategyName?: string
  state: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed'
  errorCode: string | null
  targetGroupId?: string | null
  writebackState?: 'disabled' | 'pending' | 'running' | 'completed' | 'partial' | 'failed'
  written?: number
  dup?: number
  skippedTerminal?: number
  failed?: number
  writebackErrorCode?: string | null
  createdAt: number
  items?: SelectionItem[]
  itemsTotal?: number
  itemsOffset?: number
  itemsLimit?: number
  itemsHasMore?: boolean
  actualDateRange?: { beginDate: string; endDate: string } | null
  errorDetails?: { operation: string; code: string | null; platformCode: string | number | null }[]
}

export interface SelectionItem {
  productId: string
  rank: number | null
  categoryPath: string[] | null
  rankData?: { product_info?: { image_url?: string | null; newly_on_ranking?: boolean } } | null
  basicState: string
  basicData: Record<string, unknown> | null
}

export interface SelectionBasicRequest {
  basicRequestId: string
  runId: string | null
  state: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed'
  errorCode: string | null
  items: { productId: string; basicState: string; basicData: Record<string, unknown> | null; errorCode: string | null; cached: boolean }[]
}

export interface CollectionStatus {
  candidateId: string
  taskId: string | null
  state: string
  itemStatus: string | null
  productLibraryId: string | null
  browserId?: string | null
  browserName?: string | null
  message?: string | null
  errorCode?: string | null
  relayMode?: string
  captureAvailable?: boolean
  missingFields?: ('title' | 'mainImages')[]
  updatedAt?: number
}

export interface CapturedProduct {
  productId: string
  title: string | null
  mainImages: string[]
  detailImages: string[]
  skus: { skuId: string; image: string | null; specs: { name: string | null; value: string | null }[];
    price: string; stock: number; priceSource: string }[]
}

export class ApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message)
  }
}

let credential = ''
const apiPrefix = import.meta.env.BASE_URL.replace(/\/$/, '')

export function setCredential(value: string) {
  credential = value
}

type ValidationMessage = (issues: unknown[]) => string

async function requestResponse(path: string, options: RequestInit = {}, validationMessage?: ValidationMessage): Promise<Response> {
  if (!path.startsWith('/api/v1/') || path.startsWith('//')) throw new ApiError('请求地址无效')
  const headers = new Headers(options.headers)
  headers.set('Accept', 'application/json')
  if (credential) headers.set('Authorization', `Bearer ${credential}`)
  if (options.body !== undefined) headers.set('Content-Type', 'application/json')
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 15000)
  let response: Response
  try {
    response = await fetch(`${apiPrefix}${path}`, { ...options, headers, signal: controller.signal, cache: 'no-store', redirect: 'error' })
  } catch (error) {
    throw new ApiError(error instanceof Error && error.name === 'AbortError' ? '请求超时' : '连接失败')
  } finally {
    window.clearTimeout(timer)
  }
  if (!response.ok) {
    let message = '请求失败'
    try {
      const body: unknown = await response.json()
      if (body && typeof body === 'object' && 'detail' in body) {
        if (typeof body.detail === 'string') message = body.detail
        else if (response.status === 422 && validationMessage && Array.isArray(body.detail)) {
          message = validationMessage(body.detail)
        }
      }
    } catch { /* Keep a generic error for non-JSON responses. */ }
    if (response.status === 401) window.dispatchEvent(new Event('operations:unauthorized'))
    throw new ApiError(message, response.status)
  }
  return response
}

export async function request<T>(path: string, options: RequestInit = {}, validationMessage?: ValidationMessage): Promise<T> {
  const response = await requestResponse(path, options, validationMessage)
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

export async function requestBlob(path: string): Promise<Blob> { return (await requestResponse(path)).blob() }

export const api = {
  permissions: () => request<{ items: unknown[] }>('/api/v1/tokens/permissions'),
  groups: () => request<{ groups: Group[]; ledgerRules?: {value: string; label: string}[] }>('/api/v1/groups'),
  createGroup: (name: string, ledgerRule?: string) => request<Group>('/api/v1/groups', {
    method: 'POST', body: JSON.stringify({ name, ledgerRule }),
  }),
  renameGroup: (id: string, name: string) => request<Group>(`/api/v1/groups/${encodeURIComponent(id)}`, {
    method: 'PATCH', body: JSON.stringify({ name }),
  }),
  deleteGroup: (id: string) => request<void>(`/api/v1/groups/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  candidates: (groupId: string | null, offset: number, limit: number, rankingDate: string | null, captureIncomplete = false) => {
    const query = new URLSearchParams({ today: 'false', offset: String(offset), limit: String(limit) })
    if (groupId) query.set('groupId', groupId)
    if (rankingDate) query.set('rankingDate', rankingDate)
    if (captureIncomplete) query.set('captureIncomplete', 'true')
    return request<CandidatePage>(`/api/v1/candidates?${query}`)
  },
  deleteCandidate: (id: string) => request<void>(`/api/v1/candidates/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  moveCandidate: (candidateId: string, groupId: string) =>
    request<Candidate>(`/api/v1/candidates/${encodeURIComponent(candidateId)}/group`, {
      method: 'PATCH', body: JSON.stringify({ groupId }),
    }),
  strategies: () => request<{ items: Strategy[] }>('/api/v1/strategies'),
  createStrategy: (name: string, conditions: Record<string, unknown>, enabled: boolean, targetGroupId?: string | null, autoWriteback?: boolean) =>
    request<Strategy>('/api/v1/strategies', {
      method: 'POST', body: JSON.stringify({ name, conditions, enabled, targetGroupId, autoWriteback }),
    }),
  updateStrategy: (strategy: Strategy, name: string, conditions: Record<string, unknown>, enabled: boolean, targetGroupId?: string | null, autoWriteback?: boolean) =>
    request<Strategy>(`/api/v1/strategies/${encodeURIComponent(strategy.strategyId)}`, {
      method: 'PUT',
      body: JSON.stringify({
        name, conditions, enabled, targetGroupId, autoWriteback,
        expectedVersion: strategy.version,
      }),
    }),
  deleteStrategy: (id: string) => request<void>(`/api/v1/strategies/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  capabilities: () => request<Capabilities>('/api/v1/capabilities'),
  strategySchedule: (id: string) => request<{ schedule: StrategySchedule | null }>(`/api/v1/strategies/${encodeURIComponent(id)}/schedule`),
  saveStrategySchedule: (id: string, data: ScheduleInput) => request<{ schedule: StrategySchedule }>(`/api/v1/strategies/${encodeURIComponent(id)}/schedule`, {
    method: 'PUT', body: JSON.stringify(data),
  }),
  runStrategy: (strategy: Strategy, submissionKey: string) => request<SelectionRun>(`/api/v1/strategies/${encodeURIComponent(strategy.strategyId)}/runs`, {
    method: 'POST', body: JSON.stringify({ submissionKey, expectedVersion: strategy.version }),
  }),
  selectionRuns: () => request<{ items: SelectionRun[] }>('/api/v1/selection-runs'),
  retryWriteback: (id: string) => request<SelectionRun>(`/api/v1/selection-runs/${encodeURIComponent(id)}/writeback/retry`, { method: 'POST' }),
  selectionRun: (id: string, offset?: number, limit?: number) => request<SelectionRun>(
    `/api/v1/selection-runs/${encodeURIComponent(id)}${limit === undefined ? '' : `?offset=${offset ?? 0}&limit=${limit}`}`),
  requestBasic: (productIds: string[], runId?: string, requestKey?: string, platformShopId?: string) =>
    request<SelectionBasicRequest>('/api/v1/selection-basic', {
      method: 'POST', body: JSON.stringify({ productIds, runId, requestKey, platformShopId }),
    }),
  selectionBasic: (id: string) => request<SelectionBasicRequest>(`/api/v1/selection-basic/${encodeURIComponent(id)}`),
  selectionShops: () => request<{ shops: SelectionShop[] }>('/api/v1/selection-shops'),
  requestCategories: (platformShopId: string) => request<CategoryQuery>('/api/v1/selection-categories', {
    method: 'POST', body: JSON.stringify({ platformShopId }),
  }),
  categories: (id: string) => request<CategoryQuery>(`/api/v1/selection-categories/${encodeURIComponent(id)}`),
  submitCollection: (id: string, retry = false) => request<CollectionStatus>(`/api/v1/candidates/${encodeURIComponent(id)}/collection`,
    { method: 'POST', body: retry ? JSON.stringify({ retry: true }) : undefined }),
  collectionStatus: (id: string) => request<CollectionStatus>(`/api/v1/candidates/${encodeURIComponent(id)}/collection`),
  collectionCapture: (id: string) => request<{ candidateId: string; capturedAt: number; product: CapturedProduct }>(`/api/v1/candidates/${encodeURIComponent(id)}/capture`),
}
