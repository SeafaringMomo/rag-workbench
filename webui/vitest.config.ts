import { defineConfig } from 'vitest/config'

/**
 * One vitest run over the whole workspace. The suites live beside their code in
 * every package; `base/` and `shared/` each bring their own sources into the
 * same jsdom environment, so the shared setup file is referenced from here.
 *
 * `testTimeout` is above vitest's 5 s default because two render cases here
 * genuinely exceed 5 s: each chains two fetches (config, then the service list)
 * before the first assertion can pass, and under a nine-file parallel start on
 * this machine that takes 5-6 s. The default turned those real slow renders
 * into failures that a rerun cleared; a true hang still trips this bound.
 */
export default defineConfig({
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./test-setup.ts'],
    testTimeout: 20_000,
  },
})
