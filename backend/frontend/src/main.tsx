import { useCallback, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { createPortal } from 'react-dom'
import { GlassStyles } from './components/liquid-glass/glass-layer'
import { request, type Snapshot } from './api'
import { Overview } from './Overview'
import { Players } from './Players'
import { RegistrationBatches } from './RegistrationBatches'
import { RegistrationTolerance } from './RegistrationTolerance'
import { Decisions } from './Decisions'
import { TelegramAccess } from './TelegramAccess'
import { Telegram } from './shared'
import './glass.css'

// FastAPI owns direct URLs and the no-JS rulebook. Keep a single SSE stream across routes.
const links = Array.from(document.querySelectorAll<HTMLAnchorElement>('a[data-nav]'))
const legacy: Record<string, string> = {
  '#workspace': '/players',
  '#summary': '/',
  '#decisions': '/decisions',
  '#rules': '/rules',
  '#subscriptions': '/telegram',
}
function pageName() {
  if (location.pathname === '/' && legacy[location.hash])
    history.replaceState(null, '', legacy[location.hash])
  return links.find((link) => link.pathname === location.pathname)?.dataset.nav ?? 'overview'
}
function usePage() {
  const [page, setPage] = useState(pageName)
  useEffect(() => {
    function navigate() {
      const next = pageName()
      for (const link of links) {
        if (link.dataset.nav === next) link.setAttribute('aria-current', 'page')
        else link.removeAttribute('aria-current')
      }
      document
        .querySelectorAll<HTMLElement>('[data-page]')
        .forEach((section) => (section.hidden = section.dataset.page !== next))
      const heading = document.getElementById(`${next}-title`)!
      document.body.dataset.currentPage = next
      document.title = `${heading.textContent} · RustApp`
      document.getElementById('dashboard-main')?.scrollTo(0, 0)
      setPage(next)
      heading.focus({ preventScroll: true })
    }
    function click(e: MouseEvent) {
      if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return
      const link =
        e.target instanceof Element &&
        e.target.closest<HTMLAnchorElement>('a[data-nav],a[data-home-link]')
      if (!link) return
      e.preventDefault()
      if (location.href !== link.href) history.pushState(null, '', link.href)
      navigate()
      window.scrollTo(0, 0)
    }
    if (document.body.dataset.currentPage !== pageName()) navigate()
    window.addEventListener('popstate', navigate)
    document.addEventListener('click', click)
    return () => {
      window.removeEventListener('popstate', navigate)
      document.removeEventListener('click', click)
    }
  }, [])
  return page
}
function App() {
  const page = usePage()
  const [data, setData] = useState<Snapshot>()
  const [status, setStatus] = useState('Подключение…')
  const accept = useCallback(
    (value: Snapshot) => setData((old) => (old && old.updated_at > value.updated_at ? old : value)),
    [],
  )
  useEffect(() => {
    const stream = new EventSource('/api/dashboard/events')
    stream.addEventListener('snapshot', (event) => {
      accept(JSON.parse(event.data))
      setStatus('')
    })
    stream.addEventListener('unavailable', (event) => setStatus(JSON.parse(event.data)))
    stream.onerror = () => setStatus('Переподключение · данные могут устареть')
    return () => stream.close()
  }, [accept])
  const props = data && {
    data,
    connected: !status,
    update: (patch: Partial<Snapshot>) => setData((old) => old && { ...old, ...patch }),
    refresh: async () => {
      try {
        accept(await request<Snapshot>(''))
      } catch {
        /* SSE will retry. */
      }
    },
  }
  const target = document.getElementById(`${page}-content`)
  return (
    <>
      <GlassStyles />
      <div className="dashboard-meta caption-2">
        <p id="project-meta">
          {data?.project_details?.profile?.name ?? (data && `Проект №${data.project}`)}
        </p>
        <p className="connection" role="status" data-state={status ? 'wait' : 'ok'}>
          {status || 'В сети'}
        </p>
      </div>
      {page === 'rules' && props && createPortal(
        <RegistrationBatches {...props} />, document.getElementById('batches-content')!,
      )}
      {target &&
        createPortal(
          !props ? (
            <div className="roster-loading" aria-label="Ожидаем данные">
              <span />
              <span />
              <span />
            </div>
          ) : page === 'rules' ? (
            <RegistrationTolerance {...props} />
          ) : page === 'players' ? (
            <Players {...props} />
          ) : page === 'decisions' ? (
            <Decisions {...props} />
          ) : page === 'telegram' ? (
            <>
              <TelegramAccess local={props.data.can_review_decisions} />
              <Telegram data={props.data} />
            </>
          ) : (
            <Overview {...props} />
          ),
          target,
        )}
    </>
  )
}
createRoot(document.getElementById('dashboard')!).render(<App />)
