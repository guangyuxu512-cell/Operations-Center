import { createPinia } from 'pinia'
import { createApp } from 'vue'
import { createRouter, createWebHashHistory } from 'vue-router'

import App from './App.vue'
import SelectionPage from './pages/SelectionPage.vue'
import SourcingPage from './features/sourcing/SourcingPage.vue'
import { useThemeStore } from './stores/theme'
import './shared/styles/theme.css'

const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', redirect: '/selection' },
    { path: '/selection', component: SelectionPage, meta: { moduleCode: 'selection' } },
    { path: '/shop-pricing', component: () => import('./pages/ShopPricingPage.vue'), meta: { moduleCode: 'shop-pricing' } },
    { path: '/store-products', component: () => import('./pages/StoreProductsPage.vue'), meta: { moduleCode: 'store-products' } },
    { path: '/selection/candidates/:candidateId/sourcing', component: SourcingPage, meta: { moduleCode: 'selection' } },
  ],
})
const app = createApp(App)
const pinia = createPinia()
app.use(pinia)
useThemeStore(pinia).initialize()
app.use(router)
app.mount('#app')
