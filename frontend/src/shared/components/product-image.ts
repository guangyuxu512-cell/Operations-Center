import { h } from 'vue'
import { NImage } from 'naive-ui'

export function renderProductImage(url: string | null | undefined) {
  return url ? h(NImage, { src: url, width: 48, height: 48, objectFit: 'cover' }) : '—'
}
