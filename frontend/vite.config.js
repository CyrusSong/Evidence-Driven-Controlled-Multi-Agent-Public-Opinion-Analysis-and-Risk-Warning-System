import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), 'SHANGYU_')
  const proxy = { '/api': env.SHANGYU_WORKBENCH_PROXY || 'http://127.0.0.1:8770' }
  return {
    plugins: [vue()],
    server: { host: '127.0.0.1', port: 3000, proxy },
    preview: { host: '127.0.0.1', port: 4173, proxy },
  }
})
