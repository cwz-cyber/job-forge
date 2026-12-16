import { defineConfig, searchForWorkspaceRoot } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath } from 'node:url'

export default defineConfig({
  plugins: [vue()],
  server: {
    fs: {
      allow: [
        searchForWorkspaceRoot(fileURLToPath(new URL('.', import.meta.url))),
        fileURLToPath(new URL('../src/openhaven/resume.css', import.meta.url)),
      ],
    },
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
  build: {
    rollupOptions: {
      input: {
        main: fileURLToPath(new URL('./index.html', import.meta.url)),
        jobs: fileURLToPath(new URL('./jobs/index.html', import.meta.url)),
        pending: fileURLToPath(new URL('./pending/index.html', import.meta.url)),
        settings: fileURLToPath(new URL('./settings/index.html', import.meta.url)),
      },
    },
  },
})
