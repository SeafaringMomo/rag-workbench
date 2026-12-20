import { useEffect } from 'react'
import { NavLink, Outlet } from 'react-router-dom'
import {
  ArrowLeftRight, Database, FileText, HardDrive, LayoutDashboard,
  MessageSquare, Moon, Settings, Share2, Sun, BarChart3, Sparkles,
  MessagesSquare, ScanText, SlidersHorizontal,
} from 'lucide-react'
import { useAppStore } from '../store'
import { useQuery } from '@tanstack/react-query'
import { fetchConfig } from '../api/endpoints'
import type { SettingsGroup } from '../api/types'

interface NavEntry {
  to: string
  label: string
  icon: typeof FileText
}

/**
 * The two working groups mirror the two steps of the pipeline, and each also
 * lists its own settings as a direct entry point. A gear icon used to be the
 * only way into the settings page, which meant "where do I change the AI
 * chunker" had no answer in the navigation.
 */
const NAV_SPLIT: NavEntry[] = [
  { to: '/split', label: '文档切分', icon: FileText },
  { to: '/settings/chunking', label: '迅速切分', icon: SlidersHorizontal },
  { to: '/settings/ai-chunking', label: 'AI 辅助切分', icon: Sparkles },
  { to: '/settings/qa', label: '问答对生成', icon: MessagesSquare },
  { to: '/settings/mineru', label: 'MinerU 解析', icon: ScanText },
]

const NAV_INGEST: NavEntry[] = [
  { to: '/ingest', label: '文档入库', icon: Database },
  { to: '/settings/ingest', label: '入库默认值', icon: SlidersHorizontal },
]

const NAV_ANALYSIS: NavEntry[] = [
  { to: '/graph', label: '知识图谱', icon: Share2 },
  { to: '/chat', label: '知识问答', icon: MessageSquare },
  { to: '/usage', label: 'Token 用量', icon: BarChart3 },
]

const NAV_OTHER: NavEntry[] = [
  { to: '/conversions', label: '文档转换', icon: ArrowLeftRight },
]

/** Settings groups that the sidebar already reaches by name. */
export const SETTINGS_GROUP_LINKS: SettingsGroup[] = [
  'chunking', 'ai-chunking', 'qa', 'mineru', 'ingest',
]

const IS_SETTINGS = (to: string) => to.startsWith('/settings/')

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

        <Section title="切分" entries={NAV_SPLIT} />
        <Section title="入库" entries={NAV_INGEST} />
        <Section title="分析" entries={NAV_ANALYSIS} />

        {NAV_OTHER.map(entry => <Entry key={entry.to} entry={entry} />)}

        <div className="sidebar__foot">
          <NavLink to="/storage"
                   className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
            <HardDrive size={16} /> 存储设置
          </NavLink>
          <NavLink to="/settings" end
                   className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
            <Settings size={16} /> 全部设置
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

function Section({ title, entries }: { title: string; entries: NavEntry[] }) {
  return (
    <>
      <div className="nav-group">{title}</div>
      {entries.map(entry => <Entry key={entry.to} entry={entry} />)}
    </>
  )
}

/**
 * A settings entry only highlights on its own group; without `end`, every
 * settings link would light up on all settings pages at once.
 */
function Entry({ entry }: { entry: NavEntry }) {
  const Icon = entry.icon
  return (
    <NavLink to={entry.to} end={IS_SETTINGS(entry.to)}
             className={({ isActive }) => `nav-link${isActive ? ' nav-link--active' : ''}`}>
      <Icon size={16} /> {entry.label}
    </NavLink>
  )
}
