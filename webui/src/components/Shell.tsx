import { useEffect } from 'react'
import { NavLink, Outlet } from 'react-router-dom'
import {
  ArrowLeftRight, Database, FileText, HardDrive, LayoutDashboard,
  MessageSquare, Moon, Settings, Share2, Sun, BarChart3, Cpu, Compass,
} from 'lucide-react'
import { useAppStore } from '../store'
import { useQuery } from '@tanstack/react-query'
import { fetchConfig } from '../api/endpoints'

interface NavEntry {
  to: string
  label: string
  icon: typeof FileText
}

/**
 * Navigation lists places you go to do work, not configuration. Grouping is by
 * pipeline stage: build an index, then use it. Settings live in one entry at
 * the bottom, and each page's gear icon jumps straight to the group that page
 * reads from -- putting every settings group in the sidebar made it long and
 * left no visual difference between "work here" and "configure here".
 */
const NAV_PROCESS: NavEntry[] = [
  { to: '/split', label: '文档切分', icon: FileText },
  { to: '/ingest', label: '文档入库', icon: Database },
]

const NAV_USE: NavEntry[] = [
  { to: '/chat', label: '知识问答', icon: MessageSquare },
  { to: '/graph', label: '知识图谱', icon: Share2 },
]

const NAV_TOOLS: NavEntry[] = [
  { to: '/conversions', label: '文档转换', icon: ArrowLeftRight },
  { to: '/usage', label: 'Token 用量', icon: BarChart3 },
]

/** App frame: navigation, theme toggle and the toast stack. */
export default function Shell() {
  const { theme, toggleTheme, toasts } = useAppStore()
  const config = useQuery({ queryKey: ['config'], queryFn: fetchConfig, retry: 0 })

  // The theme is applied before the first paint by the store's initialiser, but
  // a reload restores it from localStorage, so re-apply whenever it changes.
  useEffect(() => {
    document.documentElement.dataset.theme = theme
  }, [theme])

  return (
    <div className="shell">
      <nav className="sidebar">
        <div className="brand">
          <span className="brand__mark">R</span>
          <span>rag-workbench</span>
        </div>

        <NavLink to="/" end
                 className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
          <LayoutDashboard size={16} /> 总览
        </NavLink>

        <Section title="处理" icon={Cpu} entries={NAV_PROCESS} />
        <Section title="使用" icon={Compass} entries={NAV_USE} />
        <Section title="工具" entries={NAV_TOOLS} />

        <div className="sidebar__foot">
          <NavLink to="/storage"
                   className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
            <HardDrive size={16} /> 存储设置
          </NavLink>
          <NavLink to="/settings"
                   className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
            <Settings size={16} /> 设置
          </NavLink>
          <div className="row row--between small muted">
            <span>v{config.data?.version ?? '…'}</span>
            <button className="btn btn--ghost btn--icon" onClick={toggleTheme}
                    title={theme === 'dark' ? '切换到浅色' : '切换到深色'}>
              {theme === 'dark' ? <Sun size={15} /> : <Moon size={15} />}
            </button>
          </div>
        </div>
      </nav>
      <main className="main">
        <Outlet />
      </main>
      <div className="toasts">
        {toasts.map(item => (
          <div key={item.id} className={`toast toast--${item.tone}`}
               onClick={() => useAppStore.getState().dismiss(item.id)}
               role="status">
            {item.message}
          </div>
        ))}
      </div>
    </div>
  )
}

function Section({ title, icon: Icon, entries }: {
  title: string
  icon?: typeof FileText
  entries: NavEntry[]
}) {
  return (
    <>
      <div className="nav-group">
        {Icon && <Icon size={11} />} {title}
      </div>
      {entries.map(({ to, label, icon: EntryIcon }) => (
        <NavLink key={to} to={to}
                 className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
          <EntryIcon size={16} /> {label}
        </NavLink>
      ))}
    </>
  )
}
