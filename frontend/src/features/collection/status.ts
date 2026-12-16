import type { CollectionStatus } from '@/api'

export const collectionLabels: Record<string, string> = {
  submitting: '提交待确认', queued: '等待采集', running: '采集中', collecting: '采集中',
  processing_images: '图片处理中', pending_save: '等待入库', checking: '核对中', creating: '写入商品库',
  pending_verify: '等待核验', verifying: '核验中',
  completed: '已处理', attention: '需要处理', saved: '已入库', exists: '商品已存在', skipped: '已跳过',
  failed: '采集失败', uncertain: '结果待确认',
}

export const activeCollectionStates = new Set(['queued', 'running', 'processing_images'])

export function canRetryCollection(value?: CollectionStatus | null) {
  return value?.relayMode === 'native' && !!value.taskId && value.state === 'completed'
    && (value.itemStatus === 'failed' || value.itemStatus === 'skipped'
      || (value.itemStatus === 'saved' && !!value.missingFields?.length))
}

export function collectionLabel(value?: CollectionStatus | null) {
  if (value?.relayMode === 'native') {
    if (value.state === 'completed' && value.missingFields?.length) {
      return '缺' + value.missingFields.map(key => key === 'title' ? '标题' : '主图').join('和')
    }
    if (value.itemStatus === 'saved') return '已采集'
  }
  return collectionLabels[value?.itemStatus ?? ''] ?? collectionLabels[value?.state ?? ''] ?? value?.state ?? '未提交'
}
