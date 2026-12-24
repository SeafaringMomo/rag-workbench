import '@testing-library/jest-dom/vitest'

// jsdom has no `matchMedia`, and the theme store reads it at module load to pick
// the initial theme. Browsers always have it, so this shim belongs to the test
// environment rather than to the store.
if (!window.matchMedia) {
  window.matchMedia = (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }) as unknown as MediaQueryList
}
