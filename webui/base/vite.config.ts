import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

/**
 * The base shell, served by the control plane at `/`.
 *
 * `base: '/'` is required: asset URLs must be absolute because a deep link
 * such as `/settings/qa` is served the same `index.html`, and a relative
 * `./assets/...` would resolve against `/settings/` and 404.
 *
 * `npm run dev` here proxies `/api` to the FastAPI dev server, so no CORS setup
 * is needed. `npm run build` emits into `base/dist`, which FastAPI mounts.
 */
export default defineConfig({
  plugins: [react()],
  base: '/',
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        chunkFileNames: 'assets/[name]-[hash].js',
        entryFileNames: 'assets/[name]-[hash].js',
        assetFileNames: 'assets/[name]-[hash].[ext]',
      },
    },
  },
})
