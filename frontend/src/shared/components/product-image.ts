import { h } from 'vue'
import { NImage } from 'naive-ui'

export const imageRequestProps = { referrerpolicy: 'no-referrer' } as const

export function renderProductImage(url: string | null | undefined) {
  return url ? h(NImage, { src: url, width: 48, height: 48, objectFit: 'cover',
    imgProps: imageRequestProps, previewedImgProps: imageRequestProps }) : '—'
}
