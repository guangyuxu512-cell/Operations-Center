import { fileURLToPath, URL } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  base: '/operations/',
  plugins: [vue()],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  server: {
    port: 5195,
    strictPort: true,
    proxy: { '/operations/api': { target: 'http://127.0.0.1:8115', rewrite: path => path.replace(/^\/operations/, '') } },
  },
  test: { environment: 'jsdom', include: ['src/**/*.spec.ts'] },
})
