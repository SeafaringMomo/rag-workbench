import { defineConfig } from 'vitest/config'

/**
 * One vitest run over the whole workspace. The suites live beside their code in
 * every package; `base/` and `shared/` each bring their own sources into the
 * same jsdom environment, so the shared setup file is referenced from here.
 */
export default defineConfig({
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./test-setup.ts'],
  },
})
