<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Library, Store, Tags } from '@lucide/vue'
import {
  darkTheme, dateZhCN, NButton, NCard, NConfigProvider, NDialogProvider,
  NForm, NFormItem, NGlobalStyle, NInput, NMessageProvider, zhCN,
} from 'naive-ui'
import { RouterView } from 'vue-router'

import { api, setCredential } from '@/api'
import { createNaiveThemeOverrides } from '@/app/providers/naive-theme'
import AppShell from '@/shared/components/AppShell.vue'
import ThemeSelector from '@/shared/components/ThemeSelector.vue'
import { useThemeStore } from '@/stores/theme'

const theme = useThemeStore()
const naiveTheme = computed(() => theme.resolvedTheme === 'dark' ? darkTheme : null)
const overrides = computed(() => createNaiveThemeOverrides(theme.resolvedPreset))
const navigation = [{ type: 'module' as const, moduleCode: 'selection', moduleName: '选品',
  routePath: '/selection', icon: Library },
  { type: 'module' as const, moduleCode: 'store-products', moduleName: '店铺商品',
    routePath: '/store-products', icon: Store },
  { type: 'module' as const, moduleCode: 'shop-pricing', moduleName: '定价与优惠',
    routePath: '/shop-pricing', icon: Tags }]

const authenticated = ref(false)
const token = ref('')
const loading = ref(false)
const error = ref('')

async function connect() {
  const value = token.value.trim()
  if (!value || loading.value) return
  loading.value = true
  error.value = ''
  setCredential(value)
  try {
    await api.permissions()
    token.value = ''
    authenticated.value = true
  } catch (failure) {
    setCredential('')
    error.value = failure instanceof Error ? failure.message : '连接失败'
  } finally {
    loading.value = false
  }
}

function logout() {
  setCredential('')
  authenticated.value = false
}

onMounted(() => window.addEventListener('operations:unauthorized', logout))
onBeforeUnmount(() => window.removeEventListener('operations:unauthorized', logout))
</script>

<template>
  <NConfigProvider abstract :theme="naiveTheme" :theme-overrides="overrides" :locale="zhCN" :date-locale="dateZhCN">
    <NGlobalStyle />
    <NDialogProvider>
      <NMessageProvider>
        <div v-if="!authenticated" class="login">
          <NCard class="login__card" title="运营中心">
            <NForm @submit.prevent="connect">
              <NFormItem label="访问 Token" :feedback="error" :validation-status="error ? 'error' : undefined">
                <NInput v-model:value="token" type="password" show-password-on="click"
                  autocomplete="off" @keyup.enter="connect" />
              </NFormItem>
              <NButton type="primary" attr-type="submit" block :loading="loading" :disabled="!token.trim()">进入</NButton>
            </NForm>
          </NCard>
        </div>
        <AppShell v-else :navigation="navigation" app-name="运营中心">
          <template #topbar-actions>
            <ThemeSelector />
            <NButton text @click="logout">退出</NButton>
          </template>
          <RouterView />
        </AppShell>
      </NMessageProvider>
    </NDialogProvider>
  </NConfigProvider>
</template>

<style scoped>
.login {
  display: grid;
  width: 100%;
  height: 100%;
  place-items: center;
  padding: var(--space-4);
}
.login__card { width: min(100%, 400px); }
</style>
