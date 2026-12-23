import { useState } from 'react'
import { request, type LiveProps } from './api'

const units = [
  { scale: 1, label: 'сек' },
  { scale: 60, label: 'мин' },
  { scale: 3600, label: 'ч' },
  { scale: 86400, label: 'сут' },
]
const maxSeconds = 3 * 86400
const presets = [60, 300, 3600, 21600, 86400, 172800, maxSeconds]

function display(seconds: number) {
  const unit = units.findLast(({ scale }) => seconds > 60 && seconds % scale === 0) ?? units[0]
  return { value: String(seconds / unit.scale), ...unit }
}
function label(seconds: number) {
  const { value, label } = display(seconds)
  return `${value} ${label}`
}

export function RegistrationTolerance({ data, connected, update }: LiveProps) {
  const current = data.p01_tolerance_seconds
  const [draft, setDraft] = useState<{ value: string; scale: number } | null>(null)
  const [saving, setSaving] = useState(false)
  const [status, setStatus] = useState<'saved' | 'error'>()
  const { value, scale } = draft ?? display(current)
  const seconds = Number(value) * scale
  const valid = /^\d+$/.test(value) && seconds <= maxSeconds
  function edit(value: string, scale: number) {
    setDraft({ value, scale })
    setStatus(undefined)
  }
  async function save() {
    if (!connected || saving || !valid || seconds === current) return
    setSaving(true)
    setStatus(undefined)
    try {
      const result = await request<{ seconds: number }>('/p01-tolerance', { seconds })
      update({ p01_tolerance_seconds: result.seconds })
      setDraft(null)
      setStatus('saved')
    } catch {
      setStatus('error')
    } finally {
      setSaving(false)
    }
  }
  return (
    <form className="p01-form" onSubmit={(event) => { event.preventDefault(); void save() }}>
      <p>Допуск сейчас: <strong>{current === 0 ? 'точное совпадение' : `±${label(current)}`}</strong></p>
      <fieldset disabled={saving || !connected}>
        <legend className="sr-only">Допустимая разница дат регистрации Steam</legend>
        <div className="p01-presets">
          {presets.map((preset) => (
            <button type="button" key={preset} aria-pressed={valid && seconds === preset}
              onClick={() => { const next = display(preset); edit(next.value, next.scale) }}>
              {label(preset)}
            </button>
          ))}
        </div>
        <div className="p01-inputs">
          <input type="number" inputMode="numeric" min={0} step={1} max={maxSeconds / scale}
            value={value} aria-label="Допуск P01" aria-invalid={!valid}
            onChange={(event) => edit(event.target.value, scale)} />
          <select aria-label="Единица времени" value={scale}
            onChange={(event) => edit(value, Number(event.target.value))}>
            {units.map((unit) => <option key={unit.scale} value={unit.scale}>{unit.label}</option>)}
          </select>
          <button type="submit" disabled={!valid || seconds === current}>
            {saving ? 'Сохранение…' : 'Сохранить'}
          </button>
        </div>
      </fieldset>
      <p className="caption-5">От 0 (точное совпадение) до 3 суток в каждую сторону. По умолчанию — 60 сек.</p>
      {current < 120 && <p className="caption-5">Дополнительно наблюдаем совпадения до ±120 с без передачи в P02.</p>}
      {valid && seconds > 60 && (
        <p className="p01-warning">Чем шире допуск, тем чаще возможны случайные совпадения.</p>
      )}
      <p role="status" className="setting-message caption-5" data-error={!valid || status === 'error'}>
        {!valid ? `Введите целое число от 0 до ${maxSeconds / scale}.`
          : status === 'error' ? 'Не удалось сохранить допуск. Повторите попытку.'
          : status === 'saved' ? 'Допуск сохранён' : ''}
      </p>
    </form>
  )
}
