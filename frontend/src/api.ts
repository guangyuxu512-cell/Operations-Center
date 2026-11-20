export interface Group {
  groupId: string
  name: string
  purpose: 'sourcing' | 'ready' | 'custom'
  productCount: number
}

export interface Candidate {
  candidateId: string
  productId: string
  categoryPath: string[]
  groupId: string
  sourceStatus: 'pending' | 'approved' | 'rejected'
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
}

export interface Capabilities {
  selectionExecution: boolean
  centralSchedule: boolean
  collector: boolean
}

export class ApiError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message)
  }
}

let credential = ''

export function setCredential(value: string) {
  credential = value
}

export async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  if (!path.startsWith('/api/v1/') || path.startsWith('//')) throw new ApiError('请求地址无效')
  const headers = new Headers(options.headers)
  headers.set('Accept', 'application/json')
  if (credential) headers.set('Authorization', `Bearer ${credential}`)
  if (options.body !== undefined) headers.set('Content-Type', 'application/json')
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 15000)
  let response: Response
  try {
    response = await fetch(path, { ...options, headers, signal: controller.signal, cache: 'no-store', redirect: 'error' })
  } catch (error) {
    throw new ApiError(error instanceof Error && error.name === 'AbortError' ? '请求超时' : '连接失败')
  } finally {
    window.clearTimeout(timer)
  }
  if (!response.ok) {
    let message = '请求失败'
    try {
      const body: unknown = await response.json()
      if (body && typeof body === 'object' && 'detail' in body && typeof body.detail === 'string') message = body.detail
    } catch { /* Keep a generic error for non-JSON responses. */ }
    if (response.status === 401) window.dispatchEvent(new Event('operations:unauthorized'))
    throw new ApiError(message, response.status)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

export const api = {
  permissions: () => request<{ items: unknown[] }>('/api/v1/tokens/permissions'),
  groups: () => request<{ groups: Group[] }>('/api/v1/groups'),
  createGroup: (name: string) => request<Group>('/api/v1/groups', {
    method: 'POST', body: JSON.stringify({ name }),
  }),
  renameGroup: (id: string, name: string) => request<Group>(`/api/v1/groups/${encodeURIComponent(id)}`, {
    method: 'PATCH', body: JSON.stringify({ name }),
  }),
  deleteGroup: (id: string) => request<void>(`/api/v1/groups/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  candidates: (groupId: string | null, offset: number, limit: number) => {
    const query = new URLSearchParams({ today: 'true', offset: String(offset), limit: String(limit) })
    if (groupId) query.set('groupId', groupId)
    return request<CandidatePage>(`/api/v1/candidates?${query}`)
  },
  moveCandidate: (candidateId: string, groupId: string) =>
    request<Candidate>(`/api/v1/candidates/${encodeURIComponent(candidateId)}/group`, {
      method: 'PATCH', body: JSON.stringify({ groupId }),
    }),
  strategies: () => request<{ items: Strategy[] }>('/api/v1/strategies'),
  updateStrategy: (strategy: Strategy, name: string, aiCriteria: string | null) =>
    request<Strategy>(`/api/v1/strategies/${encodeURIComponent(strategy.strategyId)}`, {
      method: 'PUT',
      body: JSON.stringify({
        name, conditions: { ...strategy.conditions, aiCriteria }, enabled: strategy.enabled,
        expectedVersion: strategy.version,
      }),
    }),
  capabilities: () => request<Capabilities>('/api/v1/capabilities'),
  runStrategy: (id: string) => request<void>(`/api/v1/strategies/${encodeURIComponent(id)}/runs`, {
    method: 'POST',
  }),
}
