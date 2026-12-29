import { Component, type ErrorInfo, type ReactNode } from 'react'

interface Props {
  /** Remounting the boundary on a route change clears a page that crashed. */
  resetKey: string
  children: ReactNode
}

interface State {
  error: Error | null
}

/**
 * Keeps one broken page from blanking the whole app.
 *
 * Without a boundary a render-time throw unmounts the entire tree, and since
 * the sidebar lives inside that tree the user loses navigation too — the only
 * way out is a manual reload. This renders the failure inside the page slot so
 * the shell, the sidebar and the history stack keep working.
 */
export default class PageBoundary extends Component<Props, State> {
  state: State = { error: null }

  static getDerivedStateFromError(error: Error): State {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // The operator needs the component stack in the console; the page shows a
    // short message because a stack trace is not something a user can act on.
    console.error('page render failed', error, info.componentStack)
  }

  componentDidUpdate(previous: Props): void {
    if (previous.resetKey !== this.props.resetKey && this.state.error) {
      this.setState({ error: null })
    }
  }

  render(): ReactNode {
    if (!this.state.error) return this.props.children
    return (
      <div className="page">
        <header className="page-head">
          <div>
            <h1>页面无法渲染</h1>
            <p>这个页面在渲染时抛出了错误，其余页面仍可正常使用。</p>
          </div>
        </header>
        <div className="card">
          <pre className="small" style={{ whiteSpace: 'pre-wrap' }}>
            {this.state.error.message}
          </pre>
          <button className="btn" onClick={() => this.setState({ error: null })}>
            重试
          </button>
        </div>
      </div>
    )
  }
}
