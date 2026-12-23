export interface Player {
  steam_id: string
  name: string | null
  avatar_url: string | null
  status: 'online' | 'afk'
  trusted: boolean
  whitelist_reason: string | null
  priority: boolean
  trained: boolean
  checked_at: number | null
  session_checked_at: number | null
  seconds_connected: number | null
  active_session_ms: number | null
  project_played_ms: number | null
  playtime_lower_bound: boolean
  playtime_days: number
  playtime_as_of: number | null
  reports: number | null
  kills: number | null
  deaths: number | null
  provider: string | null
  country_code: string | null
  country_name: string | null
}

export interface Decision {
  id: number
  steam_id: string
  state: string
  verdict: string | null
  pattern: string
  reason: string
  at: number | null
  ban_id: number | null
}

export interface Batch {
  id: number
  revision: number
  start_s: number
  end_s: number
  mode: 'observe' | 'review' | 'suggested'
  stats: { total: number; seeds: number; issued: number; clear: number; ips: number; providers: number } | null
}

export interface Snapshot {
  registration_batches: Batch[]
  updated_at: string
  project: number
  moderation_server_id: number | null
  project_details: {
    profile?: { name: string }
    court?: { servers: number; created_at: number }
    tariff?: {
      tariff?: { tier: string; servers_limit: number | null }
      tariff_project_usage?: { players_db: number; servers_db: number; updated_at: number }
      active_until: number | null
      is_trial: boolean
      fetched_at: string
    }
  }
  queue: number
  ready: number
  trusted: number
  poll_seconds: number
  p01_tolerance_seconds: number
  autoban_enabled: boolean
  storage: { players: number; kills: number }
  requests_hour: number
  request_buckets: number[]
  player_growth: { day: string; delta: number | null; players: number | null }[]
  players: Player[]
  decisions: Decision[]
  unreviewed_bans: number
  can_review_decisions: boolean
  telegram_subscribers: {
    number: string
    name: string | null
    username: string | null
    since?: string
  }[]
}

export const number = new Intl.NumberFormat('ru-RU')
export const timestamp = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'medium', timeStyle: 'medium' })
export const date = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'medium' })
const hours = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 })
export function formatHours(ms: number | null, minimum = false) {
  if (ms == null || ms < 0) return '—'
  return (minimum ? '≥ ' : '') + hours.format(minimum ? Math.floor(ms / 36000) / 100 : ms / 3600000)
}

export async function request<T>(path: string, body?: object, signal?: AbortSignal): Promise<T> {
  const response = await fetch('/api/dashboard' + path, {
    signal,
    redirect: 'error',
    ...(body && {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  })
  if (response.status === 409) {
    const error = await response.json()
    throw new Error(error.detail)
  }
  if (!response.ok) throw new Error(`Сервер вернул HTTP ${response.status}`)
  return response.json()
}

export interface LiveProps {
  data: Snapshot
  connected: boolean
  update: (patch: Partial<Snapshot>) => void
  refresh: () => Promise<void>
}
