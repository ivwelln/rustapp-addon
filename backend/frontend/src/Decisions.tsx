import { Fragment, useEffect, useRef, useState, type ReactNode, type FormEvent } from 'react'
import { GlassButton } from './components/liquid-glass/glass-button'
import { timestamp, formatHours, number, request, type Decision, type LiveProps } from './api'
import { External, Search } from './shared'

interface Detail extends Decision {
  server_id: number
  joined_at: number | null
  reference_ban_id: number | null
  verdict_at: number | null
  verdict_note: string | null
  eligibility?: {
    outcome: string
    checked_at: number
    diagnostic?: string
    retry_at?: number
    http_status?: number
    combat_kills?: number
    combat_deaths?: number
    combat_from?: number
    combat_to?: number
    project_ms?: number
    active_session_ms?: number
    pirated?: boolean
  }
  rules: {
    code: string
    at: number
    settings: Record<string, number>
    evidence: {
      session_started_at?: number
      head_victims?: number
      distant_victims?: number
      repeated_kills?: number
      repeated_victims?: number
      network?: string[]
      variant?: 'whitelisted_victim' | 'distinct_victims'
      batch_id?: number
      start_s?: number
      end_s?: number
      trial_seconds?: number
      signed_at?: number
      first_seen?: number
      window_start?: number
      total?: number
      heads?: number
      prior_bans?: number[]
      private_without_date?: boolean
      kills: {
        id: number
        created_at: number
        distance: number | null
        head: boolean
        victim: string
        weapon: string
        distinct_head_hits_only: number
        head_hits_only: number
      }[]
      bans: { id: number; at: number; signed_at: number }[]
      reports: { id: number; at: number; author?: string; kill_id: number | null; delay_ms: number }[]
    }
  }[]
}
const labels: Record<string, [string, string]> = {
  pending: ['Ожидает отправки', 'warm'],
  sending: ['На сверке', 'cool'],
  confirmed: ['Бан подтверждён', 'good'],
  superseded: ['Уже заблокирован', ''],
  failed: ['Ошибка', 'error'],
  cancelled: ['Отменено', ''],
  recorded: ['Зафиксировано', ''],
}
const verdicts: Record<string, string> = {
  confirmed_cheating: 'Чит подтверждён',
  false_positive: 'Ложное срабатывание',
  inconclusive: 'Недостаточно доказательств',
}

const cancellation: Record<string, string> = {
  review_rejected: 'Вердикт модератора не подтверждает нарушение',
  whitelisted: 'Игрок в белом списке',
  session_changed: 'Игрок уже не в исходной активной сессии',
  client_unconfirmed: 'RustApp не подтвердил пиратский клиент',
  server_changed: 'Игрок не на сервере наблюдения',
  report_session_expired: 'Истекло допустимое время сессии для P11',
  profile_changed: 'Данные профиля больше не соответствуют условиям отправки',
  reference_ban_unavailable: 'Не подтверждён действующий исходный бан',
  no_ban_rule: 'Ни одно актуальное правило не разрешает отправку',
  has_teammate: 'RustApp подтвердил наличие тиммейта',
  team_unavailable: 'RustApp не подтвердил состав команды',
  non_positive_kd: 'Смертей столько же или больше, чем убийств',
  combat_unavailable: 'Не удалось подтвердить убийства и смерти за боевое окно',
  stats_unavailable: 'Годовая статистика RustApp недоступна',
  incomplete_stats: 'Годовая статистика RustApp неполная',
  session_unavailable: 'RustApp не подтвердил длительность текущей сессии',
  protected: 'Достигнут порог белого списка по часам',
}

const evidenceDate = (time?: number | null) => (time != null ? timestamp.format(time) : '—')
function Facts({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="evidence-facts">
      {items.map(
        ([label, value]) =>
          value != null && (
            <Fragment key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </Fragment>
          ),
      )}
    </dl>
  )
}
function Evidence({ record }: { record: Detail }) {
  const check = record.eligibility
  const hours =
    check?.project_ms != null
      ? formatHours(check.project_ms)
      : check && ['stats_unavailable', 'incomplete_stats'].includes(check.outcome)
        ? 'Недостаточно данных'
        : null
  return (
    <div id="decision-evidence">
      <Facts
        items={[
          ['SteamID', record.steam_id],
          ['Сервер', record.server_id],
          ['Вход в игру', evidenceDate(record.joined_at)],
          ['Состояние', labels[record.state]?.[0]],
          ['Бан RustApp', record.ban_id],
          ['Проверенный исходный бан', record.reference_ban_id],
        ]}
      />
      {check ? (
        <Facts
          items={[
            ['Проверка допуска к бану', evidenceDate(check.checked_at)],
            ['Причина отмены', record.state === 'cancelled' ? cancellation[check.outcome] : null],
            ['Подробности проверки', check.diagnostic],
            ['Повторная проверка сессии не ранее', check.retry_at ? evidenceDate(check.retry_at) : null],
            ['Статус RustApp', check.http_status],
            [
              'Убийства / смерти',
              check.combat_kills == null ? null : `${check.combat_kills} / ${check.combat_deaths}`,
            ],
            [
              'Окно подсчёта',
              check.combat_from == null
                ? null
                : `${evidenceDate(check.combat_from)} — ${evidenceDate(check.combat_to)}`,
            ],
            ['Часы RustApp за 365 дней', hours],
            [
              'В том числе текущая сессия, ч',
              check.active_session_ms == null ? null : formatHours(check.active_session_ms),
            ],
            ['Пиратский клиент подтверждён', check.pirated ? 'Да' : null],
          ]}
        />
      ) : (
        record.state === 'cancelled' && <p>Причина отмены не была сохранена.</p>
      )}
      <p>{record.reason}</p>
      {record.rules.map((rule) => {
        const { settings, evidence } = rule
        return (
          <section key={rule.code}>
            <h3>
              {rule.code} · версия {settings.version ?? '—'}
            </h3>
            <Facts
              items={[
                ['Срабатывание', evidenceDate(rule.at)],
                ['Окно, мин', settings.minutes],
                ['Число жертв', settings.victims],
                ['Дистанция от, м', settings.meters],
                ['Попаданий на жертву', settings.hits],
                ['Минимум убийств', settings.kills],
                [rule.code === 'P15' ? 'Порог повторных попаданий, %' : 'Порог попаданий в голову, %', settings.percent],
                ['Минимум жертв с повторными попаданиями', settings.repeated_victims],
                ['Возраст профиля, мин', settings.age_minutes],
                ['Номер интервала P19', evidence.batch_id],
                ['Начало интервала', evidence.start_s && evidenceDate(evidence.start_s * 1000)],
                ['Конец интервала', evidence.end_s && evidenceDate(evidence.end_s * 1000)],
                ['Наблюдение без P02, с', evidence.trial_seconds],
                ['Допуск даты Steam, с', settings.tolerance_seconds],
                ['Срок после бана, календарных месяцев', settings.months],
                ['Срок репорта после смерти, мин', settings.report_minutes],
                ['Лимит текущего подключения, мин', settings.session_minutes],
                [
                  'Начало подключения',
                  evidence.session_started_at && evidenceDate(evidence.session_started_at),
                ],
                ['Игроков убито в голову', evidence.head_victims],
                ['Игроков убито с нужной дистанции', evidence.distant_victims],
                ['Провайдер, страна и город', evidence.network?.join(', ')],
                [
                  'Условие P13',
                  { whitelisted_victim: 'Жертва из белого списка', distinct_victims: 'Серия убийств' }[
                    evidence.variant!
                  ],
                ],
                ['Дата регистрации Steam', evidence.signed_at && evidenceDate(evidence.signed_at)],
                ['Профиль создан', evidence.first_seen && evidenceDate(evidence.first_seen)],
                ['Начало полного окна', evidence.window_start && evidenceDate(evidence.window_start)],
                [
                  'Убийства в голову',
                  evidence.heads != null && evidence.total != null ? `${evidence.heads} из ${evidence.total}` : null,
                ],
                ['Убийства с повторными попаданиями только в голову', evidence.repeated_kills != null ? `${evidence.repeated_kills} из ${evidence.total}` : null],
                ['Жертвы с повторными попаданиями', evidence.repeated_victims],
                ['Исходные баны', evidence.prior_bans?.map((id) => `№${id}`).join(', ')],
                ['Закрытый Steam без даты', evidence.private_without_date ? 'Да' : null],
              ]}
            />
            {evidence.bans.map((ban) => (
              <p key={ban.id}>
                Бан №{ban.id} · {evidenceDate(ban.at)} · Steam {evidenceDate(ban.signed_at)}
              </p>
            ))}
            {!!evidence.kills.length && (
              <ul className="evidence-list">
                {evidence.kills.map((kill) => {
                  const distance = kill.distance == null ? '' : ` · ${number.format(kill.distance)} м`
                  const head = kill.head ? ' · В голову' : ''
                  const hitCount =
                    ['P10', 'P14', 'P15', 'P16'].includes(rule.code) ? kill.distinct_head_hits_only : kill.head_hits_only
                  const hits = hitCount ? ` · Попаданий в голову ${hitCount}` : ''
                  return (
                    <li
                      key={kill.id}
                    >{`${evidenceDate(kill.created_at)} · №${kill.id} · ${kill.victim} · ${kill.weapon || '—'}${distance}${head}${hits}`}</li>
                  )
                })}
              </ul>
            )}
            {!!evidence.reports?.length && (
              <ul className="evidence-list">
                {evidence.reports.map((report) => {
                  const author = report.author ? ` · Автор ${report.author}` : ''
                  const timing =
                    report.kill_id == null
                      ? ''
                      : ` · Через ${number.format(report.delay_ms / 1000)} с после убийства №${report.kill_id}`
                  return (
                    <li
                      key={report.id}
                    >{`Репорт №${report.id} · ${evidenceDate(report.at)}${author}${timing}`}</li>
                  )
                })}
              </ul>
            )}
          </section>
        )
      })}
    </div>
  )
}
function DecisionCard({
  id,
  close,
  canReview,
  refresh,
}: {
  id: number
  close: () => void
  canReview: boolean
  refresh: LiveProps['refresh']
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const [record, setRecord] = useState<Detail>()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const path = `/decisions/${id}`
  useEffect(() => {
    const controller = new AbortController()
    ref.current!.showModal()
    request<Detail>(path, undefined, controller.signal)
      .then(setRecord)
      .catch(() => {
        if (!controller.signal.aborted) setError('Не удалось загрузить решение')
      })
    return () => controller.abort()
  }, [path])
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (saving) return
    const form = new FormData(event.currentTarget)
    setSaving(true)
    setError('')
    try {
      setRecord(await request<Detail>(path, Object.fromEntries(form)))
      await refresh()
    } catch {
      setError('Не удалось сохранить вердикт')
    } finally {
      setSaving(false)
    }
  }
  return (
    <dialog id="decision-card" ref={ref} onClose={close} aria-labelledby="decision-title">
      <div className="panel-head">
        <h2 id="decision-title">Решение №{id}</h2>
        <GlassButton type="button" onClick={() => ref.current?.close()}>
          Закрыть
        </GlassButton>
      </div>
      {record && <Evidence record={record} />}
      {record && canReview && (
        <form id="decision-review" onSubmit={save}>
          <h3>Вердикт модератора</h3>
          <label htmlFor="verdict">Результат проверки</label>
          <select id="verdict" name="verdict" required defaultValue={record.verdict ?? ''}>
            <option value="">Выбрать результат</option>
            {Object.entries(verdicts).map(([value, title]) => (
              <option key={value} value={value}>
                {title}
              </option>
            ))}
          </select>
          <label htmlFor="verdict-note">Комментарий</label>
          <textarea
            id="verdict-note"
            name="note"
            maxLength={2000}
            rows={3}
            defaultValue={record.verdict_note ?? ''}
          />
          <GlassButton type="submit" disabled={saving}>
            Сохранить вердикт
          </GlassButton>
        </form>
      )}
      <p id="decision-message" data-error={!!error} role="status">
        {error ||
          (!record
            ? 'Загружаем доказательства…'
            : record.verdict_at
              ? `Сохранено ${evidenceDate(record.verdict_at)}`
              : '')}
      </p>
    </dialog>
  )
}
const shortDate = new Intl.DateTimeFormat('ru-RU', {
  day: '2-digit',
  month: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
})
export function Decisions({ data, refresh }: LiveProps) {
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<number | null>(null)
  const rows = data.decisions.filter((d) => d.steam_id.includes(query.trim()))
  return (
    <section className="panel activity">
      <div className="panel-head">
        <h2>Последние решения</h2>
        {data.unreviewed_bans > 0 && (
          <span className="decision-count caption-2">Без вердикта: {data.unreviewed_bans}</span>
        )}
      </div>
      <Search id="decision-search" label="SteamID" query={query} change={setQuery} />
      <div className="table-scroll" tabIndex={0} role="region" aria-label="Таблица решений модерации">
        <table role="table">
          <thead>
            <tr>
              {['SteamID', 'Правило и основание', 'Статус', 'Срабатывание'].map((name) => (
                <th key={name} scope="col">
                  {name}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((d) => (
              <tr key={d.id}>
                <td className="steam">{d.steam_id}</td>
                <td>
                  <button className="decision-link" onClick={() => setSelected(d.id)}>
                    {d.pattern} · №{d.id}
                  </button>
                  <span className="detail">{d.reason}</span>
                </td>
                <td>
                  <span className="status" data-tone={labels[d.state]?.[1]}>
                    {labels[d.state]?.[0] ?? d.state}
                  </span>
                  {d.ban_id != null && (
                    <div className="ban-summary">
                      <span className="detail">Бан №{d.ban_id}</span>
                      <External
                        project={data.project}
                        section="bans"
                        params={{
                          'ban-view-id': String(d.ban_id),
                          'ban-view-project': String(data.project),
                        }}
                        title={`Открыть бан №${d.ban_id} в RustApp`}
                      />
                    </div>
                  )}
                  {d.verdict && <span className="detail">{verdicts[d.verdict]}</span>}
                </td>
                <td>
                  <span className="mobile-cell-label" aria-hidden>
                    Срабатывание
                  </span>
                  {d.at ? shortDate.format(d.at) : '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {!rows.length && (
        <p className="table-empty">{query ? 'Решения не найдены' : 'Решений пока нет'}</p>
      )}
      {selected != null && (
        <DecisionCard
          id={selected}
          close={() => setSelected(null)}
          canReview={data.can_review_decisions}
          refresh={refresh}
        />
      )}
    </section>
  )
}
