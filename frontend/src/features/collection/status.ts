export const collectionLabels: Record<string, string> = {
  submitting: '提交待确认', queued: '等待采集', running: '采集中', collecting: '采集中',
  processing_images: '图片处理中', pending_save: '等待入库', checking: '核对中', creating: '写入商品库',
  pending_verify: '等待核验', verifying: '核验中',
  completed: '已处理', attention: '需要处理', saved: '已入库', exists: '商品已存在', skipped: '已跳过',
  failed: '采集失败', uncertain: '结果待确认',
}

export const activeCollectionStates = new Set(['queued', 'running', 'processing_images'])
