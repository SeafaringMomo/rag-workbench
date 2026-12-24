import { ToastStack, useTheme } from '@rag-workbench/ui'
import IngestPage from './IngestPage'

/**
 * The ingest micro-app: one page.
 *
 * The base shell mounts it for `/ingest` and passes no tab; there is nothing
 * to switch between, so this is only a mount point for `main.tsx` plus the
 * toast stack this app's own calls write to. `useTheme` applies the shell's
 * theme to this document so an embedded page matches the page around it.
 */
export default function App() {
  useTheme()
  return (
    <>
      <IngestPage />
      <ToastStack />
    </>
  )
}
