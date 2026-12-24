/**
 * The contract between the base shell and the two child apps.
 *
 * The shell loads `split` and `ingest` inside a micro-app `<iframe>`, so a
 * child cannot see the shell's window state directly. The shell pushes a small
 * payload with `microApp.setData(name, payload)`; a child reads it back with
 * `useHostData()`. This module is intentionally minimal for now — Task 15 puts
 * the real bridge (theme + tab) behind these same two hooks.
 */

export type MicroAppTheme = 'light' | 'dark'

export interface HostData {
  theme?: MicroAppTheme
  /** Which tab the base route maps to; `conversions` shares the split app. */
  tab?: string
}

/** The slice of the `micro-app` runtime this package touches. */
interface MicroAppBridge {
  getData?: (name?: string) => unknown
  addDataListener?: (callback: (data: HostData) => void) => void
  removeDataListener?: (callback: (data: HostData) => void) => void
}

declare global {
  interface Window {
    microApp?: MicroAppBridge
  }
}

/**
 * Data the shell pushed for this app. An empty object when the page is opened
 * on its own (no shell), so every consumer must treat each key as optional.
 */
export function useHostData<T extends HostData = HostData>(): T {
  const bridge = window.microApp
  if (!bridge?.getData) return {} as T
  return (bridge.getData() as T | undefined) ?? ({} as T)
}

/**
 * The theme the shell asked for, defaulting to the document's current one. The
 * caller still owns applying it; Task 15 wires the listener that re-applies on
 * change.
 */
export function useTheme(): MicroAppTheme {
  const data = useHostData()
  if (data.theme === 'light' || data.theme === 'dark') return data.theme
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light'
}
