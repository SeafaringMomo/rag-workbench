import { lazy, Suspense, type ReactNode } from 'react'
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import PageBoundary from './components/PageBoundary'
import Shell from './components/Shell'
import OverviewPage from './pages/OverviewPage'
import SplitPage from './pages/SplitPage'
import IngestPage from './pages/IngestPage'
import ChatPage from './pages/ChatPage'
import ConversionsPage from './pages/ConversionsPage'
import UsagePage from './pages/UsagePage'
import SettingsPage from './pages/SettingsPage'
import StoragePage from './pages/StoragePage'

// sigma + graphology are by far the heaviest dependency and only the graph page
// needs them, so they load on first visit instead of with the shell.
const GraphPage = lazy(() => import('./pages/GraphPage'))

/**
 * Route table. The two-page knowledge-base flow is the primary path:
 * `/split` writes a local chunk set, `/ingest` decides where it is written.
 *
 * Every page sits inside a `PageBoundary` keyed by the current path: a render
 * error shows an in-page message and navigating away recovers, instead of the
 * whole shell unmounting into a blank screen.
 */
export default function App() {
  const { pathname } = useLocation()
  const page = (element: ReactNode) => (
    <PageBoundary resetKey={pathname}>{element}</PageBoundary>
  )
  return (
    <Routes>
      <Route element={<Shell />}>
        <Route index element={page(<OverviewPage />)} />
        <Route path="split" element={page(<SplitPage />)} />
        <Route path="ingest" element={page(<IngestPage />)} />
        <Route path="graph" element={page(
          <Suspense fallback={<div className="empty">加载图谱组件…</div>}>
            <GraphPage />
          </Suspense>
        )} />
        <Route path="chat" element={page(<ChatPage />)} />
        <Route path="conversions" element={page(<ConversionsPage />)} />
        <Route path="usage" element={page(<UsagePage />)} />
        <Route path="settings" element={page(<SettingsPage />)} />
        <Route path="settings/:group" element={page(<SettingsPage />)} />
        <Route path="storage" element={page(<StoragePage />)} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  )
}
