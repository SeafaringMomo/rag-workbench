import { defineConfig } from 'vitest/config'

/**
 * One vitest run over the whole workspace. The suites live beside their code in
 * every package; `base/` and `shared/` each bring their own sources into the
 * same jsdom environment, so the shared setup file is referenced from here.
 *
 * `testTimeout` is well above vitest's 5 s default because these are jsdom
 * render tests, not unit microbenchmarks: a full run starts nine files at once
 * and the machine is shared, so a suite that finishes in 0.6 s alone can take
 * 5 s to paint its first query while the others are collecting. The default
 * turned that scheduling noise into a failure that a rerun cleared; a real hang
 * still trips this bound.
 */
export default defineConfig({
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./test-setup.ts'],
    testTimeout: 20_000,
  },
})
