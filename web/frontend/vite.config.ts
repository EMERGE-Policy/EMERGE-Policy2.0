import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// `npm run dev` serves the page with hot reload and sends /api to a running `emerge web` (EMERGE_API, default
// http://127.0.0.1:8090); `npm run build` writes dist/, which `emerge web` serves itself.
const api = process.env.EMERGE_API ?? 'http://127.0.0.1:8090'

export default defineConfig({
  plugins: [react()],
  server: { proxy: { '/api': { target: api, ws: true, changeOrigin: false } } },
  build: { chunkSizeWarningLimit: 1500 },
})
