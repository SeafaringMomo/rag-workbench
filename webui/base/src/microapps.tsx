/**
 * The micro-app runtime, kept behind a seam a unit test can replace.
 *
 * `@micro-zoe/micro-app` cannot be imported in a test: it builds a `Worker`
 * proxy at module load, and jsdom has no real `Worker`, so the import throws
 * `TypeError: Cannot create proxy with a non-object as target`. Everything that
 * needs the runtime therefore goes through this module, and the package itself
 * is only ever reached by the *dynamic* import in `bootMicroApp()` — which
 * `main.tsx` calls at browser boot and no test ever executes.
 *
 * `MicroAppHost` renders the `<micro-app>` custom element with
 * `createElement`. That is an inert unknown element in jsdom, so a test can
 * query it and inspect `name` / `iframe` without the runtime being loaded.
 */
import { createElement, useEffect, useRef, useSyncExternalStore, type ElementType } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle } from 'lucide-react'
import { Card, useAppStore } from '@rag-workbench/ui'
import { useLocation } from 'react-router-dom'
import { fetchConfig, fetchServices } from './api/endpoints'

/** The slice of the micro-app runtime the base shell uses. */
export interface MicroAppRuntime {
  setData: (name: string, data: Record<string, unknown>) => void
}

export type MicroAppName = 'split' | 'ingest'

const LABELS: Record<MicroAppName, string> = {
  split: '文档切分',
  ingest: '文档入库',
}

let runtime: MicroAppRuntime | null = null
const listeners = new Set<() => void>()

/** Install (or, with `null`, remove) the runtime; a test's fake goes here. */
export function setRuntime(next: MicroAppRuntime | null): void {
  runtime = next
  // `MicroAppHost` reads this through `useSyncExternalStore`; notifying wakes a
  // host that mounted before the dynamic import resolved, so its first payload
  // is still sent instead of being dropped.
  for (const listener of listeners) listener()
}

export function getRuntime(): MicroAppRuntime | null {
  return runtime
}

function subscribeRuntime(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

/**
 * Load and start the runtime once, at browser boot.
 *
 * The import is dynamic on purpose: `vite build` / `vite dev` still bundle the
 * package into its own chunk, while vitest never runs a line of it unless a
 * test calls this function. `main.tsx` starts it without awaiting, so the shell
 * paints while the chunk loads; a host that sends data first caches it in the
 * runtime's event centre, which the child reads on mount.
 */
export async function bootMicroApp(): Promise<void> {
  if (runtime) return
  const mod = await import('@micro-zoe/micro-app')
  const api = (mod as { default?: unknown }).default ?? mod
  const microApp = api as {
    start: () => void
    setData: (name: string, data: Record<string, unknown>) => void
  }
  microApp.start()
  setRuntime({ setData: (name, data) => microApp.setData(name, data) })
}

/** The custom element's props, typed so `createElement` is checked. */
interface MicroAppElementProps {
  name: string
  url: string
  /** The bare attribute asks the library for its iframe sandbox. */
  iframe: string
  'router-mode': string
}

const MICRO_APP_TAG = 'micro-app' as unknown as ElementType<MicroAppElementProps>

/**
 * One child app, mounted as an iframe.
 *
 * `tab` is part of the host payload: `/split` and `/conversions` are the same
 * split app, so a route change must reach the already-mounted child instead of
 * reloading it. `theme` follows the shell so an embedded child looks like the
 * page around it.
 *
 * The runtime is optional: before `bootMicroApp()` resolves, `getRuntime()` is
 * `null` and only the element is rendered. `setData` before the child mounts is
 * cached by the runtime and replayed, so the order does not matter.
 */
export function MicroAppHost({ name, url, tab }: {
  name: MicroAppName
  url: string
  tab?: string
}) {
  const theme = useAppStore(state => state.theme)
  const current = useSyncExternalStore(subscribeRuntime, getRuntime, getRuntime)

  useEffect(() => {
    current?.setData(name, { theme, tab })
  }, [current, name, theme, tab])

  return (
    <div className="micro-app-slot">
      {createElement(MICRO_APP_TAG, {
        key: name,
        name,
        url,
        iframe: '',
        'router-mode': 'pure',
      })}
    </div>
  )
}

/**
 * `/split` and `/conversions` both render this, never two different hosts.
 *
 * Two route entries with the same element type at the same tree position are
 * reconciled by React, so navigating between them only changes the `tab` prop:
 * the `<micro-app>` node is not recreated and the child keeps its state.
 */
export function SplitAppRoute() {
  const { pathname } = useLocation()
  return <ConfiguredHost name="split"
                         tab={pathname === '/conversions' ? 'conversions' : 'split'} />
}

export function IngestAppRoute() {
  return <ConfiguredHost name="ingest" />
}

/**
 * A route's host, once `/api/config` has said where that app lives and
 * `/api/services` says it is up.
 *
 * The address is the service's public base (`microapps.split` / `.ingest`),
 * not the base's own origin: the child is served by its own process, and the
 * injected `window.__API_BASE__` points back at that service.
 *
 * A blank iframe is the failure this guards against. It is only rendered when
 * the service is answerable — `running` or `external` — so every other answer
 * gets an explanation instead: a stopped service, a missing row, or a
 * `/api/config` that never delivered an address.
 *
 * Health is **latched**: once a service has answered `running`/`external`, a
 * later failed poll keeps the frame mounted. Unmounting it would destroy an
 * in-progress upload in the child over one transient `/api/services` error. The
 * notice below is only for a service that has never been healthy in this mount.
 */
function ConfiguredHost({ name, tab }: { name: MicroAppName; tab?: string }) {
  const config = useQuery({ queryKey: ['config'], queryFn: fetchConfig, retry: 0 })
  const services = useQuery({
    queryKey: ['services'],
    queryFn: fetchServices,
    retry: 0,
    // Same key and cadence as `ServiceControls` on the overview: starting a
    // service there must make the host here swap the notice for the frame
    // without a reload.
    refetchInterval: 3000,
  })
  const url = config.data?.microapps?.[name]
  const row = services.data?.services?.find(service => service.name === name)
  const healthyNow = !services.isError
    && (row?.status === 'running' || row?.status === 'external')
  // Latch: a healthy poll is sticky for the life of this mount.
  const wasHealthy = useRef(false)
  if (healthyNow) wasHealthy.current = true

  if (config.isError) {
    return (
      <Card title={LABELS[name]} hint="未能从中台读取子应用的地址。">
        <p className="small muted">刷新页面重试，或检查中台服务是否正常。</p>
      </Card>
    )
  }
  // `microapps` is optional in `AppConfig`; a server older than this shell, or
  // one with the key blanked, must say so instead of waiting forever.
  if (config.isFetched && !url) {
    return (
      <Card title={LABELS[name]} hint="子应用地址未配置。">
        <p className="small muted">
          中台的 /api/config 未返回 microapps.{name}，请检查服务配置。
        </p>
      </Card>
    )
  }
  if (!url) {
    return (
      <Card title={LABELS[name]} hint="正在获取子应用地址…">
        <p className="small muted">加载中…</p>
      </Card>
    )
  }

  // Only these two states mean "there is a page to load". A stopped service, an
  // absent row (`undefined`, e.g. the service was never registered) and a
  // failed `/api/services` call all leave a blank iframe otherwise, so each
  // renders the same notice with a direct link. Once healthy, the frame stays.
  if (healthyNow || wasHealthy.current) {
    // The frame is the first child in both branches so a banner appearing or
    // disappearing does not shift its position (and remount the child).
    return (
      <>
        <MicroAppHost name={name} url={url} tab={tab} />
        {services.isError && !healthyNow && (
          <p className="small muted" role="status" style={{ marginTop: 8 }}>
            暂时无法确认服务状态，正在重试；页面保持加载。
          </p>
        )}
      </>
    )
  }
  // The very first probe has not answered yet: say so rather than flashing the
  // warning below, which is meant for an answer, not for "still asking". An
  // error is excluded because a poll after a failure would otherwise re-enter
  // `isLoading` (v5: pending + fetching) and hide the notice it just earned.
  if (services.isLoading && !services.isError) {
    return (
      <Card title={LABELS[name]} hint="正在确认服务状态…">
        <p className="small muted">加载中…</p>
      </Card>
    )
  }
  return <ServiceUnavailable name={name} url={url} status={row?.status} />
}

/** Why a service's page cannot be embedded, and a way in regardless. */
function ServiceUnavailable({ name, url, status }: {
  name: MicroAppName
  url: string
  status?: string
}) {
  return (
    <Card title={LABELS[name]} hint="该服务当前不可用，微前端无法加载。">
      <div className="notice notice--warn" role="status">
        <AlertTriangle size={15} className="notice__icon" />
        <span>
          {status === 'stopped'
            ? '服务未运行，请先在总览页启动，'
            : '无法确认服务状态，请检查总览页的可用性，'}
          或在新标签页中直接打开。
        </span>
      </div>
      <a className="btn" href={url} target="_blank" rel="noreferrer"
         style={{ marginTop: 12 }}>
        直接打开
      </a>
    </Card>
  )
}
