import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'

type PositionTargets = {
  id: number
  original_target_ngn: string | null
  custom_target_ngn: string | null
  effective_target_ngn: string | null
}

type Position = PositionTargets & {
  slot: number
  quantity_btc: string
  entry_ngn: string | null
  cost_ngn: string
  state: string
}

type Trade = {
  id: number
  slot: number
  quantity_btc: string
  entry_ngn: string
  exit_ngn: string
  fees_ngn: string
  exit_spread_ngn: string
  profit_ngn: string
  closed_at: string
}

type Status = {
  mode: 'paper'
  scheduled: boolean
  last_successful_check?: string | null
  engine: 'scheduled' | 'inactive' | 'starting' | 'running' | 'waiting_for_market' | 'database_unavailable'
  market: string
  exchange: string
  position_limit: number
  capital_ngn: string
  position_budget_ngn: string
  cash_ngn?: string
  reserved_ngn?: string
  btc_balance?: string
  realized_profit_ngn?: string
  open_positions?: Position[]
  trades?: Trade[]
  csrf_token: string
  controls: Record<'buying' | 'selling', boolean>
  strategy?: { pullback_percent: string; recovery_percent: string; net_target_percent: string }
  decision?: { buying: string; selling: Record<string, string> }
  lookback_minutes: number
  fee_percent: string
  quote: {
    status: 'connecting' | 'fresh' | 'unavailable' | 'stale'
    as_of?: string | null
    stale_after_seconds?: number
    mid_ngn: string | null
    bid_ngn: string | null
    ask_ngn: string | null
    spread_ngn: string | null
  }
}

const formatter = new Intl.NumberFormat('en-NG', {
  style: 'currency', currency: 'NGN', minimumFractionDigits: 2,
})
const dates = new Intl.DateTimeFormat('en-NG', { dateStyle: 'medium', timeStyle: 'short' })

function money(value: string | null | undefined) {
  if (value == null) return '—'
  const [whole, fraction] = value.replace(/^-/, '').split('.')
  const amount = formatter.formatToParts(BigInt(whole)).map(
    part => part.type === 'fraction' ? fraction : part.value,
  ).join('')
  return value.startsWith('-') ? '−' + amount : amount
}

const percent = (value: string | undefined) => value === undefined ? '—' : value + '%'

const engineLabels = {
  scheduled: 'Scheduled paper trading',
  inactive: 'Database setup required',
  starting: 'Engine starting',
  running: 'Paper engine running',
  waiting_for_market: 'Waiting for a suitable order book',
  database_unavailable: 'Paper database unavailable',
}
const feedLabels = {
  connecting: 'Connecting to Quidax',
  fresh: 'Latest quote',
  unavailable: 'Feed unavailable',
  stale: 'Stale quote',
}

function PositionTargetEditor({ position, csrf, onSaved }: {
  position: Position
  csrf: string
  onSaved: (targets: PositionTargets) => void
}) {
  const [draft, setDraft] = useState(position.custom_target_ngn ?? '')
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState<{ text: string; error: boolean }>()
  useEffect(() => setDraft(position.custom_target_ngn ?? ''), [position.custom_target_ngn])

  async function save(reset: boolean) {
    const target = draft.trim()
    if (!reset && (!/^[0-9]{1,12}(?:\.[0-9]{1,2})?$/.test(target) || !/[1-9]/.test(target))) {
      setMessage({ text: 'Enter a positive NGN price below ₦1 trillion with up to two decimals.', error: true })
      return
    }
    setPending(true)
    setMessage(undefined)
    try {
      const response = await fetch('/api/positions/' + position.id + '/sell-target', {
        method: reset ? 'DELETE' : 'PUT',
        headers: { 'X-CSRF-Token': csrf, ...(reset ? {} : { 'Content-Type': 'application/json' }) },
        body: reset ? undefined : JSON.stringify({ target_ngn: target }),
      })
      if (!response.ok) {
        const text = response.status === 409 || response.status === 404 ? 'This position is no longer editable. Refresh the dashboard.' :
          response.status === 401 || response.status === 403 ? 'Your session needs to be refreshed.' : 'Target could not be saved. Try again.'
        setMessage({ text, error: true })
        return
      }
      const targets: PositionTargets = await response.json()
      setDraft(targets.custom_target_ngn ?? '')
      onSaved(targets)
      setMessage({ text: reset ? 'Original target restored.' : 'Custom target saved.', error: false })
    } catch {
      setMessage({ text: 'Could not reach the server. Refresh the dashboard before retrying.', error: true })
    } finally {
      setPending(false)
    }
  }

  return (
    <div className="mt-2 text-xs">
      <p className="text-(--muted)">Original target {money(position.original_target_ngn)}</p>
      <p className="mt-1 font-medium">Effective target {money(position.effective_target_ngn)}
        {position.custom_target_ngn !== null ? ' (custom)' : ' (original)'}</p>
      <form className="mt-3 flex flex-wrap items-end gap-2" onSubmit={event => { event.preventDefault(); void save(false) }}>
        <label className="grid gap-1">
          Custom sell target (NGN)
          <input className="w-44 rounded-lg border border-(--line) bg-black/20 px-3 py-2"
            inputMode="decimal" value={draft} onChange={event => setDraft(event.target.value)}
            placeholder="88000000" maxLength={15} disabled={pending} required />
        </label>
        <button className="rounded-lg border border-(--line) px-3 py-2 hover:bg-white/10 disabled:opacity-50"
          type="submit" disabled={pending}>Save Target</button>
        <button className="rounded-lg border border-(--line) px-3 py-2 hover:bg-white/10 disabled:opacity-50"
          type="button" disabled={pending || position.custom_target_ngn === null}
          onClick={() => void save(true)}>Reset to Original Target</button>
      </form>
      {message && <p role={message.error ? 'alert' : 'status'} className={'mt-2 ' + (message.error ? 'text-amber-300' : 'text-emerald-300')}>{message.text}</p>}
    </div>
  )
}

function App() {
  const [status, setStatus] = useState<Status>()
  const [error, setError] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [signedOut, setSignedOut] = useState(false)
  const [saving, setSaving] = useState(false)
  const [actionError, setActionError] = useState(false)
  const [now, setNow] = useState(Date.now)

  useEffect(() => {
    let stopped = false
    let refresh: number | undefined
    let controller: AbortController
    let autoRefresh = import.meta.env.DEV
    async function load() {
      controller = new AbortController()
      const timeout = window.setTimeout(() => controller.abort(), 12_000)
      try {
        const response = await fetch('/api/status', { signal: controller.signal, cache: 'no-store' })
        if (response.status === 401 || response.status === 403) {
          autoRefresh = false
          if (!stopped) {
            setStatus(undefined)
            setSignedOut(true)
          }
          return
        }
        if (!response.ok) throw new Error('Status request failed')
        const data: Status = await response.json()
        autoRefresh = !data.scheduled
        if (!stopped) {
          setNow(Date.now())
          setSignedOut(false)
          setStatus(data)
          setError(false)
        }
      } catch {
        if (!stopped) setError(true)
      } finally {
        window.clearTimeout(timeout)
        if (!stopped && autoRefresh) refresh = window.setTimeout(load, 5_000)
      }
    }
    void load()
    return () => {
      stopped = true
      window.clearTimeout(refresh)
      controller.abort()
    }
  }, [attempt])

  const quote = status?.quote
  useEffect(() => {
    if (!quote?.as_of || quote.stale_after_seconds === undefined) return
    const expires = Date.parse(quote.as_of) + quote.stale_after_seconds * 1000
    const timeout = window.setTimeout(() => setNow(Date.now()), Math.max(0, expires - Date.now() + 1))
    return () => window.clearTimeout(timeout)
  }, [quote])
  const stale = quote?.as_of && quote.stale_after_seconds !== undefined
    && now > Date.parse(quote.as_of) + quote.stale_after_seconds * 1000
  const feed = quote?.status === 'fresh' && stale ? 'stale' : quote?.status
  const trades = status?.trades
  const positions = status?.open_positions

  async function update(side?: 'buying' | 'selling') {
    if (!status) return
    setSaving(true)
    setActionError(false)
    try {
      const response = await fetch(side ? '/api/controls' : '/api/auth/logout', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': status.csrf_token },
        body: side ? JSON.stringify({ side, enabled: !status.controls[side] }) : undefined,
      })
      if (response.status === 401) {
        setSignedOut(true)
        setStatus(undefined)
        return
      }
      if (!response.ok) throw new Error('Action failed')
      if (side) {
        const controls: Status['controls'] = await response.json()
        setStatus(current => current && { ...current, controls })
      } else {
        setSignedOut(true)
        setStatus(undefined)
      }
    } catch {
      setActionError(true)
    } finally {
      setSaving(false)
    }
  }

  if (!status || signedOut) {
    const denied = new URLSearchParams(window.location.search).has('signin')
    return (
      <main className="mx-auto max-w-md px-5 py-20">
        <section className="panel p-8">
          <h1 className="text-2xl font-semibold">BTC Auto Trader</h1>
          <p className="mt-3 text-sm text-(--muted)">
            {denied ? 'Sign-in was denied. Use the authorized Google account.' :
              error ? 'Dashboard unavailable.' : signedOut ? 'Sign in to the paper-trading dashboard.' : 'Checking sign-in…'}
          </p>
          {(signedOut || error) && (
            <a className="mt-6 inline-block rounded-lg bg-(--accent) px-4 py-2 font-semibold text-black" href="/api/auth/google">
              Sign in with Google
            </a>
          )}
        </section>
      </main>
    )
  }

  return (
    <>
      <header className="border-b border-(--line)">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-5 py-5 sm:px-8">
          <div className="flex items-center gap-3 font-semibold">
            <span className="grid size-9 place-items-center rounded-xl bg-(--accent) text-xl text-black" aria-hidden="true">₿</span>
            BTC Auto Trader
          </div>
          <button type="button" className="ml-auto text-sm text-(--muted)" disabled={saving} onClick={() => void update()}>Sign out</button>
          <span className="rounded-full border border-[#614620] bg-[#312411] px-3 py-1 text-xs font-semibold text-(--accent)">Paper trading</span>
        </div>
      </header>
      <main className="mx-auto max-w-6xl px-5 py-10 sm:px-8 sm:py-14">
        <div className="mb-8 flex flex-wrap items-end justify-between gap-4">
          <div>
            <p className="mb-2 text-sm font-medium text-(--accent)">{status?.exchange ?? 'Quidax'} · {status?.market ?? 'BTC/NGN'}</p>
            <h1 className="text-4xl font-semibold tracking-tight sm:text-5xl">Trading overview</h1>
          </div>
          <p role="status" className="flex items-center gap-2 text-sm text-(--muted)">
            <span className={'size-2 rounded-full ' + (!error && status?.engine === 'running' ? 'bg-emerald-400' : 'bg-amber-400')} />
            {error ? 'API unavailable' : status ? engineLabels[status.engine] : 'Connecting to API'}
          </p>
        </div>
        {error && (
          <div className="panel mb-5 flex flex-wrap items-center justify-between gap-3 p-4 text-sm">
            <p>{status ? 'Showing the last dashboard update.' : 'Start the FastAPI backend to load your dashboard.'}</p>
            <button className="rounded-lg border border-(--line) px-3 py-2 hover:bg-white/10" onClick={() => setAttempt(attempt + 1)}>Retry connection</button>
          </div>
        )}

        <section className="panel mb-5 p-5" aria-label="Trading controls">
          <div className="flex flex-wrap gap-3">
            {(['buying', 'selling'] as const).map(side => (
              <button type="button" key={side} disabled={saving || error || status.engine === 'database_unavailable'}
                className="rounded-lg border border-(--line) px-4 py-2 capitalize hover:bg-white/10 disabled:opacity-50"
                onClick={() => void update(side)}>
                {status.controls[side] ? 'Stop' : 'Start'} {side === 'buying' ? 'Buying' : 'Selling'}
              </button>
            ))}
          </div>
          {actionError && <p role="alert" className="mt-2 text-sm text-amber-300">Action failed. Refresh before trying again.</p>}
          {status.decision && (
            <p className="mt-3 text-sm text-(--muted)">
              Last buying decision: {status.decision.buying.replaceAll('_', ' ')}
              {Object.entries(status.decision.selling).map(([slot, decision]) =>
                ' · Slot ' + slot + ': ' + decision.replaceAll('_', ' '))}
            </p>
          )}
        </section>

        <section className="panel mb-5 flex flex-wrap items-end justify-between gap-5 p-5" aria-labelledby="market">
          <div>
            <h2 id="market" className="text-sm text-(--muted)">BTC/NGN midpoint</h2>
            <p className="mt-1 text-3xl font-semibold tabular-nums">{money(quote?.mid_ngn)}</p>
          </div>
          <dl className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
            <div><dt className="text-(--muted)">Bid</dt><dd>{money(quote?.bid_ngn)}</dd></div>
            <div><dt className="text-(--muted)">Ask</dt><dd>{money(quote?.ask_ngn)}</dd></div>
            <div><dt className="text-(--muted)">Spread</dt><dd>{money(quote?.spread_ngn)}</dd></div>
          </dl>
          <div className="text-xs text-(--muted)">
            <p>{error ? 'Last known quote' : feed ? feedLabels[feed] : 'Waiting for quote'}</p>
            {quote?.as_of && <time dateTime={quote.as_of}>{dates.format(new Date(quote.as_of))}</time>}
            {status?.scheduled && (
              <div className="mt-2">
                <p>Last successful check {status.last_successful_check ? dates.format(new Date(status.last_successful_check)) : '—'}</p>
                <button className="mt-2 rounded-lg border border-(--line) px-3 py-2 hover:bg-white/10" onClick={() => setAttempt(value => value + 1)}>Refresh dashboard</button>
              </div>
            )}
          </div>
        </section>

        <dl className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          {[
            ['Available cash', money(status?.cash_ngn)],
            ['Capital in positions', money(status?.reserved_ngn)],
            ['BTC held', status?.btc_balance ?? '—'],
            ['Realized net profit', money(status?.realized_profit_ngn)],
          ].map(([label, value]) => (
            <div className="panel min-w-0 p-4 sm:p-5" key={label}>
              <dt className="text-sm text-(--muted)">{label}</dt>
              <dd className="mt-2 break-all text-xl font-semibold tabular-nums sm:text-2xl">{value}</dd>
            </div>
          ))}
        </dl>

        <div className="mt-5 grid gap-5 md:grid-cols-[minmax(0,1.6fr)_minmax(0,1fr)]">
          <section className="panel overflow-hidden" aria-labelledby="positions">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-(--line) p-5">
              <h2 className="text-lg font-semibold" id="positions">Position slots</h2>
              <span className="text-xs text-(--muted)">{positions ? positions.length + ' / ' + status?.position_limit + ' occupied' : 'Ledger unavailable'}</span>
            </div>
            <ul className="divide-y divide-(--line)">
              {Array.from({ length: status?.position_limit ?? 5 }, (_, index) => {
                const position = positions?.find(item => item.slot === index + 1)
                return (
                  <li className="px-5 py-3.5 text-sm" key={index}>
                    <div className="flex items-center justify-between gap-3">
                      <span>Position {index + 1}</span>
                      <span className={position ? 'text-emerald-300' : 'text-(--muted)'}>
                        {position ? position.state + ' · ' + position.quantity_btc + ' BTC' : positions ? 'Available' : '—'}
                      </span>
                    </div>
                    {position && <p className="mt-1 text-xs text-(--muted)">Entry {money(position.entry_ngn)} · Cost {money(position.cost_ngn)}</p>}
                    {position?.state === 'open' && <PositionTargetEditor key={position.id} position={position}
                      csrf={status.csrf_token} onSaved={targets => setStatus(current => current && {
                        ...current,
                        open_positions: current.open_positions?.map(item => item.id === targets.id ? { ...item, ...targets } : item),
                      })} />}
                  </li>
                )
              })}
            </ul>
          </section>
          <section className="panel p-5" aria-labelledby="strategy">
            <h2 className="text-lg font-semibold" id="strategy">Dip and recovery</h2>
            <dl className="mt-3 divide-y divide-(--line) text-sm">
              {[
                ['Starting paper capital', money(status?.capital_ngn)],
                ['Budget per position', money(status?.position_budget_ngn)],
                ['Lookback', status ? status.lookback_minutes + ' min' : '—'],
                ['Required pullback', percent(status.strategy?.pullback_percent)],
                ['Required recovery', percent(status.strategy?.recovery_percent)],
                ['Net target on new trades', percent(status.strategy?.net_target_percent)],
                ['Simulated fee per side', percent(status?.fee_percent)],
              ].map(([label, value]) => (
                <div className="flex justify-between gap-4 py-3" key={label}>
                  <dt className="text-(--muted)">{label}</dt>
                  <dd className="font-medium tabular-nums">{value}</dd>
                </div>
              ))}
            </dl>
          </section>
        </div>
        <section className="panel mt-5 overflow-hidden" aria-labelledby="trades">
          <h2 id="trades" className="p-5 text-lg font-semibold">Completed trades</h2>
          {trades?.length ? (
            <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Recent completed trades">
              <table className="w-full whitespace-nowrap text-left text-sm">
                <thead className="border-y border-(--line) text-xs text-(--muted)">
                  <tr>{['Closed', 'Slot', 'BTC', 'Entry', 'Exit', 'Fees', 'Exit spread', 'Net profit'].map(label => <th key={label} scope="col" className="px-4 py-3 font-medium">{label}</th>)}</tr>
                </thead>
                <tbody className="divide-y divide-(--line) tabular-nums">
                  {trades.map(trade => (
                    <tr key={trade.id}>
                      {[
                        dates.format(new Date(trade.closed_at)), trade.slot, trade.quantity_btc,
                        money(trade.entry_ngn), money(trade.exit_ngn), money(trade.fees_ngn),
                        money(trade.exit_spread_ngn), money(trade.profit_ngn),
                      ].map((value, index) => <td key={index} className="px-4 py-3">{value}</td>)}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="border-t border-(--line) px-5 py-4 text-sm text-(--muted)">{trades ? 'No completed paper trades yet.' : 'Paper trade history is unavailable.'}</p>}
        </section>
      </main>
    </>
  )
}

createRoot(document.getElementById('root')!).render(<App />)
