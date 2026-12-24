import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

/**
 * The split micro-app, served by its own service (:5181) and loaded inside the
 * base shell's iframe. `base: '/'` keeps asset URLs absolute: the iframe
 * requests `/split/...` from the child's own origin, so a relative URL would
 * resolve against the iframe's virtual path and miss the assets.
 */
export default defineConfig({
  plugins: [react()],
  base: '/',
  server: { port: 5181 },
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
