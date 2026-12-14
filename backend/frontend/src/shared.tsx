import { useState } from 'react'
import { date, type Snapshot } from './api'

export function Search({
  id,
  label,
  query,
  change,
}: {
  id: string
  label: string
  query: string
  change: (query: string) => void
}) {
  return (
    <div className="table-tools">
      <input
        type="search"
        id={id}
        className="dashboard-search"
        placeholder={label}
        aria-label={label}
        autoCapitalize="off"
        spellCheck={false}
        value={query}
        onChange={(e) => change(e.target.value)}
      />
    </div>
  )
}
export function External({
  project,
  section,
  params,
  title,
}: {
  project: number
  section: 'players' | 'bans'
  params: Record<string, string>
  title: string
}) {
  return (
    <a
      href={`https://rustapp.io/${project}/${section}?${new URLSearchParams(params)}`}
      className="rustapp-link"
      target="_blank"
      rel="noopener noreferrer"
      title={title}
      aria-label={title}
    >
      <img src="/dashboard-assets/rustapp.ico" alt="" width="16" height="16" />
    </a>
  )
}
export function Telegram({ data }: { data: Snapshot }) {
  const [search, setSearch] = useState('')
  const query = search.trim().toLowerCase()
  const all = data.telegram_subscribers
  const matches = all.filter((item) =>
    [item.number, item.name, item.username && `@${item.username}`].some((s) =>
      s?.toLowerCase().includes(query),
    ),
  )
  return (
    <section className="panel activity">
      <div className="panel-head">
        <h2>Активные подписки</h2>
        <p>
          {matches.length} из {all.length}
        </p>
      </div>
      <Search id="telegram-search" label="Имя, @username или номер" query={search} change={setSearch} />
      <ul className="telegram-list">
        {matches.map((item) => {
          const tag = item.username && `@${item.username}`
          return (
            <li key={item.number} className="telegram-subscriber">
              <span className="telegram-avatar" aria-hidden>
                {Array.from(item.name || item.username || '↗')[0].toUpperCase()}
              </span>
              <div className="telegram-identity">
                <strong>{item.name || tag || 'Имя недоступно'}</strong>
                <span>
                  {item.name && tag ? `${tag} · ` : ''}Подписка №{item.number}
                </span>
                {item.since && <span>С {date.format(new Date(item.since))}</span>}
              </div>
            </li>
          )
        })}
      </ul>
      {!matches.length && (
        <p className="table-empty">{query ? 'Подписки не найдены' : 'У бота пока нет подписчиков'}</p>
      )}
    </section>
  )
}
