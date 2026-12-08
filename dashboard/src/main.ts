import { createApp } from 'vue'
import { createPinia } from 'pinia'
import vuetify from '@/plugins/vuetify'
import router from '@/router'
import App from '@/App.vue'
import { reveal } from '@/directives/reveal'
import { setOutageReporter } from '@/api/transport'
import { useConnectionStore } from '@/stores/connection'
import { applyStoredTheme } from '@/composables/useTheme'

import '@mdi/font/css/materialdesignicons.css'
import '@/styles/tokens.css'
import '@/styles/motion.css'
import '@/styles/tap-targets.css'
import '@/styles/paper.css'

applyStoredTheme()

const pinia = createPinia()
const app = createApp(App).use(vuetify).use(router).use(pinia).directive('reveal', reveal)

// Failed /api calls through the unified transport feed the connection banner.
// Installed before mount so the very first requests of a view are covered.
const connection = useConnectionStore(pinia)
setOutageReporter(() => connection.reportFailure())

app.mount('#app')
