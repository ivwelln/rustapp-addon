import { Fragment, useEffect, useState } from 'react'
import { GlassCard } from './components/liquid-glass/glass-card'
import { formatHours, number, timestamp, request, type LiveProps, type Player } from './api'
import { External, Search } from './shared'

const regions = new Intl.DisplayNames(['ru'], { type: 'region', fallback: 'none' })
const clock = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
function duration(s: number) {
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60]
    .map((n) => String(n).padStart(2, '0'))
    .join(':')
}
function CheckAge({
  checked,
  now,
  interval,
}: {
  checked: number | null
  now: number
  interval: number
}) {
  const limit = Math.max(60, interval * 2)
  const seconds = checked ? Math.max(0, Math.floor((now - checked) / 1000)) : null
  const [age, label] =
    seconds == null
      ? ['unknown', 'нет проверок']
      : seconds <= limit
        ? ['recent', 'недавно']
        : seconds <= limit * 3
          ? ['late', 'давно']
          : ['stale', 'очень давно']
  return (
    <span
      className="check-age"
      data-age={age}
      title={
        checked
          ? `Последняя проверка: ${timestamp.format(checked)} (${seconds} с назад)`
          : 'Автоматической проверки ещё не было'
      }
    >
      {label}
    </span>
  )
}
function Whitelist({
  player,
  connected,
  change,
}: {
  player: Player
  connected: boolean
  change: () => Promise<void>
}) {
  const [saving, setSaving] = useState(false)
  const manual = player.whitelist_reason === 'manual'
  if (player.trusted && !manual) {
    const title =
      player.whitelist_reason === 'license'
        ? 'Белый список по лицензии'
        : player.whitelist_reason === 'playtime'
          ? 'Белый список по игровому времени'
          : 'В белом списке'
    return (
      <span className="trust" title={title} role="img" aria-label={title}>
        ✓
      </span>
    )
  }
  const action = manual ? 'Убрать ручную отметку из белого списка' : 'Добавить в белый список'
  return (
    <button
      type="button"
      className="whitelist-action"
      data-remove={manual}
      title={action}
      aria-label={`${action} — ${player.name || player.steam_id}`}
      disabled={saving || !connected}
      onClick={async () => {
        setSaving(true)
        try {
          await change()
        } finally {
          setSaving(false)
        }
      }}
    >
      {manual ? '×' : '✓'}
    </button>
  )
}
function Mobile({ name }: { name: string }) {
  return (
    <span className="mobile-cell-label" aria-hidden>
      {name}
    </span>
  )
}
export function Players({ data, connected, refresh }: LiveProps) {
  const [query, setQuery] = useState('')
  const [notice, setNotice] = useState('')
  const [now, setNow] = useState(() => Date.parse(data.updated_at))
  useEffect(() => {
    const start = performance.now()
    const tick = () => setNow(Date.parse(data.updated_at) + performance.now() - start)
    tick()
    const timer = setInterval(tick, 1000)
    return () => clearInterval(timer)
  }, [data.updated_at])
  const term = query.trim().toLowerCase()
  const all = data.players
  const afk = all.filter((p) => p.status === 'afk').length
  const rows = all.filter((p) => p.steam_id.includes(term) || p.name?.toLowerCase().includes(term))
  async function change(p: Player) {
    setNotice('')
    try {
      await request(`/players/${encodeURIComponent(p.steam_id)}/whitelist`, { enabled: !p.trusted })
      setNotice('Белый список обновлён.')
      await refresh()
    } catch {
      setNotice('Не удалось обновить белый список. Повторите попытку.')
    }
  }
  return (
    <>
      <div className="player-stats">
        <GlassCard className="panel">
          <div className="metrics">
            <article className="metric">
              <h2>На серверах</h2>
              <strong id="online-total">{all.length}</strong>
              <p>
                Онлайн: {all.length - afk}, AFK: {afk}
              </p>
            </article>
            <article className="metric">
              <h2>Белый список</h2>
              <strong>{number.format(data.trusted)}</strong>
              <p>{all.filter((p) => p.trusted).length} сейчас на серверах</p>
            </article>
          </div>
        </GlassCard>
        <GlassCard className="panel archive">
          <h2>Записи в базе</h2>
          <dl className="archive-totals">
            <div>
              <dt>Игроки</dt>
              <dd>{number.format(data.storage.players)}</dd>
            </div>
            <div>
              <dt>Убийства</dt>
              <dd>{number.format(data.storage.kills)}</dd>
            </div>
          </dl>
        </GlassCard>
      </div>
      <section className="panel activity">
        <div className="panel-head">
          <div>
            <h2>Игроки на серверах</h2>
            <p>Обновлено в {clock.format(new Date(data.updated_at))}</p>
          </div>
        </div>
        <Search id="search" label="Имя или SteamID" query={query} change={setQuery} />
        {notice && (
          <p
            className="setting-message whitelist-message"
            data-error={notice.startsWith('Не')}
            role="status"
          >
            {notice}
          </p>
        )}
        <div
          className="table-scroll"
          id="activity-table"
          tabIndex={0}
          role="region"
          aria-label="Таблица мониторинга"
        >
          <table className="roster" role="table">
            <thead>
              <tr>
                {['Имя', 'K/D', 'Часы за год', 'SteamID', 'Белый список', 'Провайдер', 'Страна'].map(
                  (name) => (
                    <th key={name} scope="col">
                      {name}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody id="rows">
              {rows.map((p, i) => {
                const name = p.name || 'Имя неизвестно'
                const code = p.country_code?.toUpperCase()
                const country = (code && /^[A-Z]{2}$/.test(code) && regions.of(code)) || p.country_name
                const time = p.seconds_connected
                const title =
                  time == null
                    ? 'Нет подтверждённого таймера текущей сессии'
                    : `Сессия RustApp: ${number.format(time)} с на ${timestamp.format(p.session_checked_at!)}`
                const hoursTitle = [
                  p.playtime_as_of
                    ? `Часы RustApp по всем серверам проекта на ${timestamp.format(p.playtime_as_of)}.`
                    : 'Годовые часы RustApp пока неизвестны.',
                  p.active_session_ms != null &&
                    `Текущая сессия по RustApp: ${formatHours(p.active_session_ms)} ч.`,
                  p.trained && 'Исследовательский срез готов.',
                ]
                  .filter(Boolean)
                  .join(' ')
                return (
                  <Fragment key={p.steam_id}>
                    {p.trusted && i > 0 && !rows[i - 1].trusted && (
                      <tr className="group-divider">
                        <td colSpan={7}>Белый список</td>
                      </tr>
                    )}
                    <tr data-priority={p.priority} data-trusted={p.trusted}>
                      <td>
                        <div className="player-cell">
                          <div className="player-avatar-group">
                            <span className="avatar" aria-hidden>
                              {Array.from(name)[0].toUpperCase()}
                              {p.avatar_url && (
                                <img
                                  width={32}
                                  height={32}
                                  loading="lazy"
                                  src={p.avatar_url}
                                  alt=""
                                  referrerPolicy="no-referrer"
                                  onError={(e) => (e.currentTarget.hidden = true)}
                                />
                              )}
                            </span>
                            <span className="report-count" data-positive={!!p.reports} title="Репорты">
                              {p.reports ?? '—'}
                            </span>
                          </div>
                          <div className="player-info">
                            <div className="player-name-line">
                              <span className="player-name">{name}</span>
                              <External
                                section="players"
                                project={data.project}
                                params={{ player: p.steam_id }}
                                title={`Открыть ${name} в RustApp`}
                              />
                              <CheckAge checked={p.checked_at} now={now} interval={data.poll_seconds} />
                            </div>
                            <div className="player-meta">
                              <span className="player-state" data-afk={p.status === 'afk'}>
                                {p.status === 'afk' ? 'AFK' : 'Онлайн'}
                              </span>
                              <span className="session-time" title={title} aria-label={title}>
                                <span className="check-clock" aria-hidden />
                                {time == null ? '—' : duration(time)}
                              </span>
                            </div>
                          </div>
                        </div>
                      </td>
                      <td
                        className="combat-cell number"
                        title={
                          p.priority
                            ? 'Вне белого списка: больше 5 убийств и меньше 2 смертей'
                            : 'Убийства и смерти за 24 часа'
                        }
                      >
                        <Mobile name="K/D" />
                        {p.kills ?? '—'}
                        <span className="combat-separator">/</span>
                        {p.deaths ?? '—'}
                      </td>
                      <td className="playtime-cell number" title={hoursTitle}>
                        <Mobile name="Часы за год" />
                        {formatHours(
                          p.project_played_ms,
                          p.playtime_lower_bound || p.playtime_days < 365,
                        )}
                      </td>
                      <td className="steam">{p.steam_id}</td>
                      <td className="whitelist-cell">
                        <Whitelist player={p} connected={connected} change={() => change(p)} />
                      </td>
                      <td className="provider">
                        <Mobile name="Провайдер" />
                        {p.provider || '—'}
                      </td>
                      <td className="country">
                        <Mobile name="Страна" />
                        {country || '—'}
                      </td>
                    </tr>
                  </Fragment>
                )
              })}
            </tbody>
          </table>
        </div>
        {!rows.length && (
          <p className="table-empty">
            {term ? 'Игроки по этому запросу не найдены' : 'На серверах сейчас нет игроков'}
          </p>
        )}
        <div className="table-footer">
          <span>
            Показано {rows.length} из {all.length}
          </span>
          <span>Сессия по RustApp · чч:мм:сс</span>
          <span>K/D за 24 ч по собранной боевой ленте</span>
        </div>
      </section>
    </>
  )
}
