import { create } from 'zustand'

export type Theme = 'light' | 'dark'

interface Toast {
  id: number
  message: string
  tone: 'info' | 'ok' | 'error'
}

interface AppState {
  theme: Theme
  toasts: Toast[]
  setTheme: (theme: Theme) => void
  toggleTheme: () => void
  toast: (message: string, tone?: Toast['tone']) => void
  dismiss: (id: number) => void
}

const STORAGE_KEY = 'rag-workbench.theme'

function initialTheme(): Theme {
  const stored = window.localStorage.getItem(STORAGE_KEY)
  if (stored === 'light' || stored === 'dark') return stored
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

let toastId = 0

/**
 * App-wide UI state only; server data lives in react-query.
 *
 * This lives in the shared package because every app toasts something: the base
 * shell for service control and storage, the child apps for their own failed
 * calls. Each document gets its own module instance, so a toast raised inside
 * the split iframe is rendered by that app's own `ToastStack`, not the base's.
 */
export const useAppStore = create<AppState>(set => ({
  theme: initialTheme(),
  toasts: [],
  setTheme: theme => {
    window.localStorage.setItem(STORAGE_KEY, theme)
    document.documentElement.dataset.theme = theme
    set({ theme })
  },
  toggleTheme: () => set(state => {
    const theme: Theme = state.theme === 'dark' ? 'light' : 'dark'
    window.localStorage.setItem(STORAGE_KEY, theme)
    document.documentElement.dataset.theme = theme
    return { theme }
  }),
  toast: (message, tone = 'info') => {
    const id = ++toastId
    set(state => ({ toasts: [...state.toasts, { id, message, tone }] }))
    // Errors stay long enough to read; confirmations fade quickly.
    window.setTimeout(() => {
      set(state => ({ toasts: state.toasts.filter(item => item.id !== id) }))
    }, tone === 'error' ? 9000 : 3500)
  },
  dismiss: id => set(state => ({ toasts: state.toasts.filter(item => item.id !== id) })),
}))
