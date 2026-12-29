import { useState } from 'react'
import { ToastStack, useHostData, useTheme } from '@rag-workbench/ui'
import SplitPage from './SplitPage'
import ConversionsPage from './ConversionsPage'

type Tab = 'split' | 'conversions'

/**
 * Which of the app's two pages to show.
 *
 * The base shell mounts the *same* app for `/split` and `/conversions` and
 * passes the route as `{ tab }` in host data; a standalone open (no shell)
 * defaults to the splitter. The tab row below keeps both pages reachable when
 * this app is opened on its own; inside the shell the sidebar is the primary
 * control, so the row is a second, harmless way in.
 *
 * A click on the row is an override that lasts until the shell pushes a new
 * tab — otherwise the host's payload would snap the page back to the route the
 * user just left.
 *
 * The theme comes from the same payload (`useTheme` applies it to this
 * document), so an embedded split page goes dark with the shell.
 */
export default function App() {
  useTheme()
  const { tab } = useHostData<{ tab?: string }>()
  const hostTab: Tab = tab === 'conversions' ? 'conversions' : 'split'
  const [override, setOverride] = useState<Tab | null>(null)
  const [seenHost, setSeenHost] = useState<Tab>(hostTab)
  // A changed host payload wins over a stale override (the shell navigated).
  if (hostTab !== seenHost) {
    setSeenHost(hostTab)
    setOverride(null)
  }
  const active = override ?? hostTab

  return (
    <>
      <div className="row" role="tablist" aria-label="切分应用页签"
           style={{ marginBottom: 14 }}>
        <button role="tab" aria-selected={active === 'split'}
                className={`btn${active === 'split' ? ' btn--primary' : ''}`}
                onClick={() => setOverride('split')}>
          切分
        </button>
        <button role="tab" aria-selected={active === 'conversions'}
                className={`btn${active === 'conversions' ? ' btn--primary' : ''}`}
                onClick={() => setOverride('conversions')}>
          转换
        </button>
      </div>
      {active === 'conversions' ? <ConversionsPage /> : <SplitPage />}
      <ToastStack />
    </>
  )
}
