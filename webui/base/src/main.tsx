import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import App from './App'
import { bootMicroApp } from './microapps'
import '@rag-workbench/ui/src/app.css'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // The workbench is single-user; polling pages pass an explicit interval.
      retry: 1,
      refetchOnWindowFocus: false,
      staleTime: 5_000,
    },
  },
})

const container = document.getElementById('root')
if (!container) throw new Error('missing #root')

// Start the micro-app runtime without awaiting it: the shell paints while its
// chunk loads, and a host that sends data before the runtime is ready has that
// payload cached and replayed when the child mounts. Deliberately a dynamic
// import — see `microapps.tsx`.
void bootMicroApp()

createRoot(container).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
)
