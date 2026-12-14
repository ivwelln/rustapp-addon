import { useEffect, useRef, useState } from 'react'
import { GlassButton } from './components/liquid-glass/glass-button'
import { GlassCard } from './components/liquid-glass/glass-card'
import { GlassTabs } from './components/liquid-glass/glass-tabs'
import { Switch } from './components/liquid-glass/controls/Switch'
import { RangeSlider } from './components/liquid-glass/controls/RangeSlider'
import { date, number, request, type LiveProps, type Snapshot } from './api'

type Series = {
  kind: 'line' | 'bar'
  mode: string
  floor?: number
  empty: string
  format: (amount: number) => string
  points: { tick: string; label: string; value: number | null }[]
}
declare class DashboardChart {
  constructor(frame: HTMLDivElement)
  set(options: Series): void
  destroy(): void
}
const webGL = Boolean(document.createElement('canvas').getContext('webgl2'))
const minuteTime = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' })
const dateTime = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'medium', timeStyle: 'short' })
const day = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long', timeZone: 'UTC' })
const tick = new Intl.DateTimeFormat('ru-RU', { day: '2-digit', month: '2-digit', timeZone: 'UTC' })
const signed = new Intl.NumberFormat('ru-RU', { signDisplay: 'exceptZero' })
function Chart({ id, title, series }: { id: string; title: string; series: Series }) {
  const frame = useRef<HTMLDivElement>(null)
  const chart = useRef<DashboardChart | null>(null)
  useEffect(() => {
    chart.current = new DashboardChart(frame.current!)
    return () => chart.current?.destroy()
  }, [])
  useEffect(() => chart.current?.set(series), [series])
  return (
    <div
      className="chart-frame"
      id={id}
      ref={frame}
      role="group"
      aria-label={title}
      aria-describedby="chart-help"
      tabIndex={-1}
    >
      <svg aria-hidden="true" />
      <div className="chart-tooltip" aria-hidden="true" hidden>
        <strong />
        <span />
      </div>
      <p className="chart-empty">Ожидаем данные…</p>
      <p className="chart-announcement sr-only" aria-live="polite" />
    </div>
  )
}
function Project({ data }: { data: Snapshot }) {
  const { court, tariff: sub } = data.project_details ?? {}
  const plan = sub?.tariff,
    usage = sub?.tariff_project_usage,
    limit = plan?.servers_limit
  const facts = [
    ['Сервер наблюдения', data.moderation_server_id != null ? `№${data.moderation_server_id}` : null],
    [
      'Тариф RustApp',
      plan?.tier &&
        plan.tier[0].toUpperCase() + plan.tier.slice(1) + (sub?.is_trial ? ' · пробный' : ''),
    ],
    [
      'Действует до',
      sub?.active_until ? (
        <time title={dateTime.format(sub.active_until)}>
          {sub.active_until && new Date(sub.active_until).toLocaleDateString('ru-RU')} ·{' '}
          {minuteTime.format(sub.active_until)}
        </time>
      ) : null,
    ],
    ['Игроков в базе RustApp', usage?.players_db != null ? number.format(usage.players_db) : null],
    [
      'Серверы по тарифу',
      usage?.servers_db != null
        ? `${usage.servers_db}${limit != null ? ` из ${limit}` : ''}`
        : limit != null
          ? `До ${limit}`
          : null,
    ],
    ['Серверов в проекте', court?.servers],
    ['Проект создан', court && date.format(court.created_at)],
  ] as const
  return (
    <GlassCard className="panel project-overview" blur={14} tint={0.42}>
      <h2>Проект и сервер</h2>
      <dl className="project-facts">
        {facts.map(
          ([label, value]) =>
            value != null && (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ),
        )}
      </dl>
      <p className="project-status caption-2">
        {sub ? `Проверка тарифа ${dateTime.format(new Date(sub.fetched_at))}` : 'Тариф пока недоступен'}
        {usage?.updated_at && ` · Использование на ${dateTime.format(usage.updated_at)}`}
      </p>
    </GlassCard>
  )
}
function Settings({ data, connected, update }: LiveProps) {
  const [draft, setDraft] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const [failure, setFailure] = useState(false)
  const seconds = draft ?? data.poll_seconds
  async function save(enabled?: boolean) {
    if (saving || !connected) return
    setSaving(true)
    setNotice('')
    setFailure(false)
    try {
      if (enabled == null) {
        const result = await request<{ seconds: number }>('/poll-interval', { seconds })
        update({ poll_seconds: result.seconds })
        setDraft(null)
        setNotice('Интервал сохранён')
      } else {
        const result = await request<{ enabled: boolean }>('/autoban', { enabled })
        update({ autoban_enabled: result.enabled })
        setNotice(result.enabled ? 'Автобаны включены' : 'Автобаны выключены')
      }
    } catch {
      setNotice('Не удалось обновить настройки. Повторите попытку.')
      setFailure(true)
    } finally {
      setSaving(false)
    }
  }
  return (
    <GlassCard className="panel settings" blur={14} tint={0.5}>
      <h2>Настройки модерации</h2>
      <div className="settings-summary">
        <article className="metric">
          <h3>Очередь проверок</h3>
          <strong>{number.format(data.queue)}</strong>
          <p>Готовы: {data.ready}</p>
        </article>
        <article className="metric">
          <h3>Автобаны</h3>
          {webGL ? (
            <Switch
              key={String(failure)}
              label={data.autoban_enabled ? 'Включены' : 'Выключены'}
              checked={data.autoban_enabled}
              disabled={!connected || saving}
              color="#87b936"
              onChange={save}
            />
          ) : (
            <label className="native-switch">
              <input
                type="checkbox"
                role="switch"
                checked={data.autoban_enabled}
                disabled={!connected || saving}
                onChange={(event) => save(event.currentTarget.checked)}
              />
              {data.autoban_enabled ? 'Включены' : 'Выключены'}
            </label>
          )}
        </article>
      </div>
      <div className="poll-controls">
        <div inert={!connected || saving}>
          {webGL ? (
            <RangeSlider
              value={seconds}
              onChange={(value) => {
                setDraft(value)
                setNotice('')
              }}
              min={10}
              max={180}
              step={1}
              label="Интервал проверки, с"
              color="#d6ee91"
            />
          ) : (
            <label className="native-slider">
              Интервал проверки: {seconds} с
              <input
                type="range"
                value={seconds}
                min={10}
                max={180}
                onChange={(event) => {
                  setDraft(event.currentTarget.valueAsNumber)
                  setNotice('')
                }}
              />
            </label>
          )}
          <div className="interval-bounds">
            <span>10 с</span>
            <span>180 с</span>
          </div>
        </div>
        <GlassButton
          disabled={!connected || saving || seconds === data.poll_seconds}
          onClick={() => save()}
        >
          Сохранить
        </GlassButton>
      </div>
      <p className="setting-message caption-5" role="status" data-error={failure}>
        {notice}
      </p>
    </GlassCard>
  )
}
export function Overview(props: LiveProps) {
  const { data } = props
  const [mode, setMode] = useState<'players' | 'delta'>('delta')
  const count = mode === 'players'
  const last = data.player_growth.findLast((item) => item[mode] != null)
  const minute = Math.floor(Date.parse(data.updated_at) / 60000)
  return (
    <>
      <Project data={data} />
      <div className="overview-grid">
        <Settings {...props} />
        <GlassCard className="panel chart-panel chart-traffic" tint={0.48} blur={14}>
          <div className="chart-heading">
            <div>
              <p className="chart-kicker">Нагрузка · 60 минут</p>
              <h2>Запросы к RustApp</h2>
            </div>
            <p className="chart-summary">
              <strong>{number.format(data.requests_hour)}</strong>
              <span>за последний час</span>
            </p>
          </div>
          <Chart
            id="traffic-chart"
            title="Запросы к RustApp по минутам"
            series={{
              kind: 'bar',
              mode: 'traffic',
              floor: 4,
              empty: 'Нет данных о запросах',
              format: (n) => `Запросов: ${number.format(n)}`,
              points: data.request_buckets.map((value, i, list) => {
                const tick = minuteTime.format((minute - list.length + 1 + i) * 60000)
                return { tick, label: `${tick} · за минуту`, value }
              }),
            }}
          />
        </GlassCard>
      </div>
      <GlassCard className="panel chart-panel chart-growth" blur={14} tint={0.48}>
        <div className="chart-heading">
          <div>
            <p className="chart-kicker">История · 30 дней</p>
            <h2>Динамика игроков</h2>
          </div>
          <GlassTabs
            aria-label="Данные графика игроков"
            value={mode}
            onValueChange={setMode}
            options={[
              { value: 'delta', label: 'Прирост' },
              { value: 'players', label: 'Всего в БД' },
            ]}
          />
        </div>
        <div className="chart-growth-metrics">
          <p className="chart-summary">
            <strong>{last ? (count ? number : signed).format(last[mode]!) : '—'}</strong>
            <span>
              {count ? 'Игроков в последнем снимке' : 'Новых игроков за день'}
              {last && ` · ${day.format(new Date(last.day))}`}
            </span>
          </p>
        </div>
        <Chart
          id="growth-chart"
          title="История количества игроков"
          series={{
            kind: count ? 'line' : 'bar',
            mode,
            empty: count
              ? 'Снимков ещё нет. Первый появится после 23:00 МСК.'
              : 'Для расчёта нужны снимки за два соседних дня.',
            format: (n) => `${count ? 'Игроков в базе' : 'Новых игроков'}: ${number.format(n)}`,
            points: data.player_growth.map((item) => ({
              tick: tick.format(new Date(item.day)),
              label: day.format(new Date(item.day)),
              value: item[mode],
            })),
          }}
        />
        <p className="chart-note">
          Один снимок в день в 23:00 МСК. При сбое повторяем через 5 минут. Прирост — разница между двумя
          соседними дневными снимками.
        </p>
      </GlassCard>
      <p className="sr-only" id="chart-help">
        Наведите курсор, коснитесь графика или используйте клавиши со стрелками, чтобы узнать точное
        значение.
      </p>
    </>
  )
}
