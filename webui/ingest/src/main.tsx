import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import App from './App'
import '@rag-workbench/ui/src/app.css'

/**
 * A micro-app loads inside the base shell's iframe, where the address bar
 * belongs to the parent document — a BrowserRouter here would read the wrong
 * URL and rewrite history nobody sees. The shell passes the active tab as host
 * data instead, so routing is in memory for now.
 */
const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 5_000 },
  },
})

const container = document.getElementById('root')
if (!container) throw new Error('missing #root')

createRoot(container).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <App />
      </MemoryRouter>
    </QueryClientProvider>
  </StrictMode>,
)
