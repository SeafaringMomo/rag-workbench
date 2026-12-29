/**
 * The contract between the base shell and the two child apps.
 *
 * The shell loads `split` and `ingest` inside a micro-app `<iframe>`, so a
 * child cannot see the shell's window state directly. The shell pushes a small
 * payload with `microApp.setData(name, payload)`; a child reads it back with
 * `useHostData()`. This module is intentionally minimal for now — Task 15 puts
 * the real bridge (theme + tab) behind these same two hooks.
 */
import { useEffect, useState } from 'react'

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

/** The payload the shell pushed, or `{}` when this page was opened on its own. */
function readHostData<T extends HostData>(): T {
  const bridge = window.microApp
  if (!bridge?.getData) return {} as T
  return (bridge.getData() as T | undefined) ?? ({} as T)
}

/**
 * Data the shell pushed for this app.
 *
 * Read on mount (the shell calls `setData` before the iframe's app renders) and
 * again on every `datachange`, so a route change in the shell — `/split` →
 * `/conversions` — reaches an already-mounted child instead of leaving it on
 * the old tab. An empty object when the page is opened on its own, so every
 * consumer must treat each key as optional.
 */
export function useHostData<T extends HostData = HostData>(): T {
  const [data, setData] = useState<T>(readHostData<T>)

  useEffect(() => {
    // The bridge may be installed after this module loaded, so re-read here
    // rather than trusting the initial state alone.
    setData(readHostData<T>())
    const bridge = window.microApp
    if (!bridge?.addDataListener) return
    const listener = (next: HostData) => setData((next ?? {}) as T)
    bridge.addDataListener(listener)
    return () => bridge.removeDataListener?.(listener)
  }, [])

  return data
}

/**
 * The theme the shell asked for, applied to this document as it changes.
 *
 * Inside the shell the base owns the toggle and the child is a separate
 * document with its own `<html>`, so the host payload is the only thing that
 * can make an embedded child dark. A page opened on its own (no `theme` in the
 * payload) keeps whatever its document already says and is left alone.
 */
export function useTheme(): MicroAppTheme {
  const data = useHostData()
  const hostTheme = data.theme === 'light' || data.theme === 'dark' ? data.theme : null

  useEffect(() => {
    if (hostTheme) document.documentElement.dataset.theme = hostTheme
  }, [hostTheme])

  if (hostTheme) return hostTheme
  return document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light'
}
