import { lazy, Suspense, type ReactNode } from 'react'
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import PageBoundary from './components/PageBoundary'
import Shell from './components/Shell'
import OverviewPage from './pages/OverviewPage'
import ChatPage from './pages/ChatPage'
import UsagePage from './pages/UsagePage'
import StoragePage from './pages/StoragePage'
import { IngestAppRoute, SplitAppRoute } from './microapps'

// sigma + graphology are by far the heaviest dependency and only the graph page
// needs them, so they load on first visit instead of with the shell.
const GraphPage = lazy(() => import('./pages/GraphPage'))

/**
 * Route table for the control plane's own pages.
 *
 * `/split`, `/conversions` and `/ingest` are the two child apps, loaded as
 * micro-apps from the base shell. The split app answers both `/split` and
 * `/conversions` and is told which tab to show through host data; the two
 * routes render the *same* component at the same tree position, so navigating
 * between them updates a prop instead of remounting the iframe.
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
        <Route path="split" element={page(<SplitAppRoute />)} />
        <Route path="ingest" element={page(<IngestAppRoute />)} />
        <Route path="graph" element={page(
          <Suspense fallback={<div className="empty">加载图谱组件…</div>}>
            <GraphPage />
          </Suspense>
        )} />
        <Route path="chat" element={page(<ChatPage />)} />
        <Route path="conversions" element={page(<SplitAppRoute />)} />
        <Route path="usage" element={page(<UsagePage />)} />
        <Route path="storage" element={page(<StoragePage />)} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  )
}
