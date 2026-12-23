import { useState } from 'react'
import { timestamp } from './api'

const states = { active: 'Активен', pending: 'Ждёт активации', expired: 'Истёк', revoked: 'Отозван' }
interface Grant {
  id: number
  status: keyof typeof states
  discord_id: string
  telegram_id: string | null
  username: string | null
  name: string | null
  created_at: string
  expires_at: string
  activated_at: string | null
  revoked_at: string | null
  permissions: string[]
}
interface Access {
  permissions: Record<string, string>
  grants: Grant[]
}
const time = (value: string) => timestamp.format(new Date(value))

export function TelegramAccess({ local }: { local: boolean }) {
  const [secret, setSecret] = useState('')
  const [access, setAccess] = useState<Access>()
  const [discord, setDiscord] = useState('')
  const [rights, setRights] = useState<string[]>([])
  const [key, setKey] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [copied, setCopied] = useState(false)
  const [filter, setFilter] = useState('')

  function lock() {
    setAccess(undefined)
    setSecret('')
    setKey('')
    setDiscord('')
    setRights([])
    setFilter('')
    setError('')
  }
  async function change(action: 'list' | 'issue' | 'revoke', id?: number) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const response = await fetch('/api/dashboard/telegram-access', {
        method: 'PUT', redirect: 'error', cache: 'no-store',
        headers: { 'Content-Type': 'application/json', 'X-RustApp-Admin': secret.trim() },
        body: JSON.stringify(action === 'issue' ? { action, discord_id: discord, permissions: rights } : { action, id }),
      })
      const result = await response.json()
      if (!response.ok) {
        if (response.status === 403) lock()
        setError(typeof result.detail === 'string' ? result.detail : 'Проверьте Discord ID и права.')
        return
      }
      setAccess({ grants: result.grants, permissions: result.permissions })
      if (result.key) {
        setCopied(false)
        setKey(result.key)
        setFilter('')
        setDiscord('')
        setRights([])
      } else if (action === 'revoke') setKey('')
    } catch {
      setError('Нет ответа сервера. Обновите список перед повторной выдачей.')
    } finally {
      setBusy(false)
    }
  }
  function toggle(code: string, checked: boolean) {
    const next = new Set(rights)
    if (checked) {
      next.add(code)
      if (['ban', 'whitelist', 'screenshots'].includes(code)) next.add('cards')
      if (code === 'ban') next.add('notifications')
    } else {
      next.delete(code)
      if (code === 'cards') {
        next.delete('whitelist')
        next.delete('screenshots')
      }
      if (code === 'cards' || code === 'notifications') next.delete('ban')
    }
    setRights([...next])
  }
  const matches = access?.grants.filter(g => [g.discord_id, g.telegram_id, g.name, g.username]
    .some(field => field?.toLowerCase().includes(filter.trim().replace(/^@/, '').toLowerCase())))
  return <section className="panel tg-access">
    <div className="tg-actions">
      <h2>Доступ модераторов</h2>
      {access && <button className="refresh" disabled={busy} onClick={lock}>Закрыть управление</button>}
    </div>
    {!access ? <form onSubmit={e => { e.preventDefault(); void change('list') }}>
      <p>Выдача и отзыв ключей доступны только владельцу. Это не ключ для входа в бот.</p>
      <div className="tg-actions">
        <input className="dashboard-search" type="password" autoComplete="off" required={!local}
          value={secret} onChange={e => setSecret(e.target.value)} aria-label="Секрет владельца"
          placeholder={local ? 'Секрет владельца, если задан' : 'Секрет владельца'} />
        <button className="refresh" disabled={busy}>Открыть управление</button>
      </div>
    </form> : <>
      {key ? <section className="tg-invite">
        <h3>Передайте ключ модератору лично</h3>
        <p>Ключ виден только сейчас. Для активации отправьте его в личный чат с ботом без команды. Доступ получит первый отправитель.</p>
        <code>{key}</code>
        <div className="tg-actions">
          <button className="refresh" onClick={async () => {
            try { await navigator.clipboard.writeText(key); setCopied(true) }
            catch { setError('Скопируйте ключ вручную.') }
          }}>{copied ? 'Скопировано' : 'Копировать ключ'}</button>
          <button className="refresh" onClick={() => setKey('')}>Скрыть ключ</button>
        </div>
      </section> : <form onSubmit={e => { e.preventDefault(); void change('issue') }}>
        <label>Discord ID модератора
          <input className="dashboard-search" type="text" inputMode="numeric" required
            pattern="[1-9][0-9]{16,19}" maxLength={20} autoComplete="off" value={discord}
            onChange={e => setDiscord(e.target.value.trim())} placeholder="Числовой ID, не никнейм" />
        </label>
        <fieldset disabled={busy}>
          <legend>Разрешить в боте</legend>
          <div className="tg-rights">
            {Object.entries(access.permissions).map(([code, label]) =>
              <label key={code}><input type="checkbox" checked={rights.includes(code)}
                onChange={e => toggle(code, e.target.checked)} />{label}</label>)}
          </div>
        </fieldset>
        <p>Активация в течение 24 часов. После активации доступ действует до отзыва. Discord ID — для учёта, владение аккаунтом бот не проверяет.</p>
        {rights.includes('ban') && <p className="p01-warning">Ручной бан действует на всех серверах, даже для игроков в белом списке.</p>}
        <button className="refresh tg-primary" disabled={busy || !rights.length}>Создать ключ</button>
      </form>}
      <h3>Выданные ключи · {access.grants.length}</h3>
      <div className="tg-actions">
        <input type="search" className="dashboard-search" placeholder="Discord ID, Telegram ID или имя"
          aria-label="Поиск модератора" value={filter} onChange={e => setFilter(e.target.value)} />
        <button className="refresh" disabled={busy} onClick={() => void change('list')}>Обновить</button>
      </div>
      {matches?.map(g => <article key={g.id}>
        <div className="tg-actions">
          <strong>№{g.id} · Discord {g.discord_id}</strong>
          <span data-state={g.status}>{states[g.status]}</span>
        </div>
        {g.telegram_id && <p>Telegram: {g.name} {g.username && `@${g.username}`} · ID {g.telegram_id}</p>}
        <p>Выдан: {time(g.created_at)}
          {g.activated_at && ` · Активирован: ${time(g.activated_at)}`}
          {g.status === 'pending' && ` · Активировать до: ${time(g.expires_at)}`}
          {g.revoked_at && ` · Отозван: ${time(g.revoked_at)}`}</p>
        <p>{g.permissions.map(p => access.permissions[p]).join(' · ')}</p>
        {(g.status === 'active' || g.status === 'pending') && <button className="refresh" disabled={busy}
          onClick={() => { if (confirm(`Отозвать доступ №${g.id} для Discord ${g.discord_id}?`)) void change('revoke', g.id) }}>
          Отозвать доступ</button>}
      </article>)}
      {!matches?.length && <p>Нет подходящих ключей</p>}
    </>}
    {error && <p className="notice" role="alert">{error}</p>}
  </section>
}
