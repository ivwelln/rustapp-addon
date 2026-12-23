import { useState } from 'react'
import { request, type Batch, type LiveProps } from './api'

const labels = { suggested: 'Предложение P20', review: 'Приоритет', observe: 'Наблюдение' }
const display = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'Europe/Moscow', dateStyle: 'short', timeStyle: 'medium',
})
// datetime-local has no offset: always read and write as Moscow time, not browser time.
function local(seconds: number) {
  return new Date((seconds + 10800) * 1000).toISOString().slice(0, 19)
}
function seconds(value: string) {
  return Date.parse(value + '+03:00') / 1000
}

export function RegistrationBatches({ data, connected, update }: LiveProps) {
  const [editing, edit] = useState<Batch | 'new' | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const current = editing && editing !== 'new' ? editing : null
  const rows = [...(data.registration_batches ?? [])].sort((a, b) =>
    Number(b.mode === 'suggested') - Number(a.mode === 'suggested'))

  async function save(change: object) {
    if (!connected || busy) return
    setBusy(true)
    setMessage('')
    try {
      update(await request<{ registration_batches: Batch[] }>('/registration-batches', change))
      edit(null)
      setMessage('Сохранено')
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Не удалось сохранить интервал')
    } finally {
      setBusy(false)
    }
  }
  return <div className="p01-form batch-list">
    <fieldset disabled={busy || !connected}>
      <legend className="sr-only">Регистрации Steam · МСК</legend>
      {editing ? <form className="batch-editor" key={current?.id ?? 'new'} onSubmit={event => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        const start_s = seconds(String(form.get('start')))
        const end_s = seconds(String(form.get('end')))
        if (!(end_s >= start_s && end_s - start_s < 259200)) {
          setMessage('Проверьте границы: от одной секунды до трёх суток включительно.')
          return
        }
        void save({ id: current?.id, revision: current?.revision, start_s, end_s, mode: form.get('mode') })
      }}>
        <label>Начало · МСК<input type="datetime-local" name="start" required step={1}
          defaultValue={current ? local(current.start_s) : ''} /></label>
        <label>Конец · МСК<input type="datetime-local" name="end" required step={1}
          defaultValue={current ? local(current.end_s) : ''} /></label>
        <label>Метка в Telegram<select name="mode" defaultValue={current?.mode === 'review' ? 'review' : 'observe'}>
          <option value="observe">Наблюдение</option><option value="review">Приоритет</option>
        </select></label>
        <div className="p01-presets">
          <button type="submit">Сохранить</button>
          <button type="button" onClick={() => { edit(null); setMessage('') }}>Отмена</button>
        </div>
      </form> : <button onClick={() => { edit('new'); setMessage('') }}>+ Добавить интервал</button>}
      <p role="status" className="setting-message">{message}</p>
      {rows.map(row => {
        const { id, revision, start_s, end_s, mode, stats } = row
        const suggestion = mode === 'suggested'
        return <article key={id}>
          <strong>№{id} · {labels[mode]}</strong>
          <p>{display.format(start_s * 1000)} — {display.format(end_s * 1000)}</p>
          {stats ? <p className="caption-5">Аккаунтов: {stats.total} · Независимых банов за читы: {stats.seeds}
            {' '}· Без активного бана: {stats.clear} · IP: {stats.ips} · Провайдеров: {stats.providers}
            {!suggestion && ` · Бан по карточке: ${stats.issued}`}</p>
            : <p className="caption-5">Статистика появится после сверки банов</p>}
          <div className="p01-presets">
            <button disabled={!!editing} onClick={() => { edit(row); setMessage('') }}>
              {suggestion ? 'Добавить в P19' : 'Изменить'}
            </button>
            <button disabled={!!editing} onClick={() => {
              if (confirm(`Убрать интервал №${id} и исключить из предложений P20?`)) {
                void save({ id, revision, start_s, end_s, mode: suggestion ? 'ignored' : 'remove' })
              }
            }}>{suggestion ? 'Игнорировать' : 'Удалить'}</button>
          </div>
        </article>
      })}
    </fieldset>
  </div>
}
