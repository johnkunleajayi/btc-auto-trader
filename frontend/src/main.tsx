import LiveDashboard from "./LiveDashboard"
import type { LiveStatus } from "./LiveTrading"
import ExchangeConnection from "./ExchangeConnection"
import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'
import { BitcoinCoin } from './BitcoinCoin'
import { LandingPage } from './LandingPage'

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

type Allocation = {
  authorized_capital_ngn: string
  position_budget_ngn: string
  allocation_remaining_ngn: string
  allocation_overcommitted: boolean
}

type Status = Partial<Allocation> & {
  mode: 'paper'
  scheduled: boolean
  last_successful_check?: string | null
  engine: 'scheduled' | 'inactive' | 'starting' | 'running' | 'waiting_for_market' | 'database_unavailable'
  market: string
  exchange: string
  position_limit: number
  capital_ngn: string
  minimum_allocation_ngn?: string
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
    <div className="mt-2 text-sm">
      <dl className="position-values">
        <div><dt>Original target</dt><dd>{money(position.original_target_ngn)}</dd></div>
        <div><dt>Effective target</dt><dd>{money(position.effective_target_ngn)}</dd></div>
      </dl>
      <form className="target-form" onSubmit={event => { event.preventDefault(); void save(false) }}>
        <label className="grid gap-1">
          Custom sell target (NGN)
          <input className="field"
            inputMode="decimal" value={draft} onChange={event => setDraft(event.target.value)}
            maxLength={15} disabled={pending} required />
        </label>
        <button className="button primary"
          type="submit" disabled={pending}>Save Target</button>
        <button className="button"
          type="button" disabled={pending || position.custom_target_ngn === null}
          onClick={() => void save(true)}>Reset to Original Target</button>
      </form>
      {message && <p role={message.error ? 'alert' : 'status'} className={'mt-2 ' + (message.error ? 'negative' : 'positive')}>{message.text}</p>}
    </div>
  )
}

const sections = [['overview', 'Overview'], ['capital', 'Trading Capital'], ['positions', 'Positions'], ['strategy', 'Strategy'], ['trades', 'Trade History'], ['exchange', 'Exchange Connection']]

function DashboardNavigation({ live }: { live: boolean }) {
  const [active, setActive] = useState(() => window.location.hash.slice(1) || 'overview')
  useEffect(() => {
    const sync = () => setActive(window.location.hash.slice(1) || 'overview')
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])

  return (
    <aside className="sidebar">
      <div className="sidebar-brand">
        <img src="/brand/logo-dark.svg" width="188" height="37" alt="BTC Auto Trader" />
        <BitcoinCoin />
      </div>
      <nav aria-label="Dashboard sections">
        {sections.filter(([id]) => !live || id !== 'strategy').map(([id, label]) => (
          <a key={id} href={'#' + id} aria-current={active === id ? 'location' : undefined}>{label}</a>
        ))}
      </nav>
    </aside>
  )
}

function PositionCard({ slot, position, available, csrf, onSaved }: {
  slot: number
  position?: Position
  available: boolean
  csrf: string
  onSaved: (targets: PositionTargets) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const panelId = 'position-details-' + slot
  return (
    <li className="position">
      <div className="position-heading">
        <h3>Position {slot}</h3>
        <span className={'pill ' + (position?.state === 'open' ? 'open' : '')}>
          {position?.state ?? (available ? 'Available' : 'Unavailable')}
        </span>
      </div>
      {position && <>
        <p className="position-quantity">{position.quantity_btc} BTC</p>
        <dl className="position-values">
          <div><dt>Entry price</dt><dd>{money(position.entry_ngn)}</dd></div>
          <div><dt>Effective automatic sell target</dt><dd>{money(position.effective_target_ngn)}</dd></div>
        </dl>
        <span className="target-kind">{position.custom_target_ngn === null ? 'Original target' : 'Custom target'}</span>
        {position.state === 'open' && <>
          <button className="button manage-position" type="button" aria-expanded={expanded} aria-controls={panelId}
            onClick={() => setExpanded(value => !value)}>
            <span>{expanded ? 'Hide Position Details' : 'Manage Position'}</span>
            <span className="position-chevron" aria-hidden="true" />
          </button>
          <div className="position-details" id={panelId} hidden={!expanded}>
            <dl className="position-values"><div><dt>Committed capital</dt><dd>{money(position.cost_ngn)}</dd></div></dl>
            <PositionTargetEditor position={position} csrf={csrf} onSaved={onSaved} />
          </div>
        </>}
      </>}
    </li>
  )
}

function profitClass(value?: string) {
  if (!value || !/[1-9]/.test(value)) return ''
  return value.startsWith('-') ? 'negative' : 'positive'
}

function CapitalAllocation({ status, onSaved }: { status: Status; onSaved: (data: Allocation) => void }) {
  const [amount, setAmount] = useState(status.authorized_capital_ngn ?? '')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<{ text: string; error: boolean }>()
  useEffect(() => setAmount(status.authorized_capital_ngn ?? ''), [status.authorized_capital_ngn])

  async function save() {
    setBusy(true)
    setNotice(undefined)
    try {
      const response = await fetch('/api/capital-allocation', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': status.csrf_token },
        body: JSON.stringify({ authorized_capital_ngn: amount.trim() }),
      })
      if (response.status === 422) {
        setNotice({ text: 'Enter at least ' + money(status.minimum_allocation_ngn) + ' and less than ₦1 trillion, with up to two decimals.', error: true })
        return
      }
      if (!response.ok) throw new Error('Allocation update failed')
      onSaved(await response.json())
      setNotice({ text: 'Allocation saved for future buys.', error: false })
    } catch {
      setNotice({ text: 'Allocation could not be saved. Refresh and try again.', error: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <section id="capital" className="panel p-4" aria-labelledby="capital-title">
      <h2 id="capital-title" className="font-semibold">Trading Capital Allocation</h2>
      <p className="mt-1 text-sm text-(--muted)">Set the maximum committed to automated buys.</p>
      <form className="mt-4 grid gap-2" onSubmit={event => { event.preventDefault(); void save() }}>
        <label htmlFor="allocation" className="text-sm font-medium">Authorized capital (NGN)</label>
        <input id="allocation" className="field" inputMode="decimal" maxLength={15} required value={amount}
          onChange={event => setAmount(event.target.value)} disabled={busy || !status.authorized_capital_ngn} />
        <button className="button primary" disabled={busy || !status.authorized_capital_ngn}>Save Allocation</button>
      </form>
      <dl className="mt-3 grid grid-cols-2 gap-2 text-sm">
        <div><dt className="text-(--muted)">Budget per slot</dt><dd className="font-semibold">{money(status.position_budget_ngn)}</dd></div>
        <div><dt className="text-(--muted)">Uncommitted limit</dt><dd className="font-semibold">{money(status.allocation_remaining_ngn)}</dd></div>
      </dl>
      {status.allocation_overcommitted && <p className="negative mt-3 text-sm">Commitments exceed the limit. New buys are blocked until sufficient capacity is freed.</p>}
      <p className="mt-3 text-sm text-(--muted)">Buys also require sufficient paper cash.</p>
      {notice && <p role={notice.error ? 'alert' : 'status'} className={'mt-2 text-sm ' + (notice.error ? 'negative' : 'positive')}>{notice.text}</p>}
    </section>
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
  const [liveStatus, setLiveStatus] = useState<LiveStatus>()
  const [liveChecked, setLiveChecked] = useState(false)
  const [selectedView, setSelectedView] = useState<'paper' | 'live'>()
  const ownerSession = status?.csrf_token
  const defaultView = liveStatus && (['active', 'recovering', 'degraded'].includes(liveStatus.mode)
    || liveStatus.last_live_schedule_slot || liveStatus.orders.length > 0 || liveStatus.positions.length > 0)
    ? 'live' : 'paper'
  const view = selectedView ?? defaultView

  async function refreshLive(signal?: AbortSignal) {
    const response = await fetch('/api/exchange/live', { cache: 'no-store', signal })
    if (!response.ok) throw new Error('Live status unavailable.')
    const data: LiveStatus = await response.json()
    if (!signal?.aborted) setLiveStatus(data)
  }

  useEffect(() => {
    if (!ownerSession) {
      setLiveChecked(false)
      setLiveStatus(undefined)
      setSelectedView(undefined)
      return
    }
    const controller = new AbortController()
    const timeout = window.setTimeout(() => controller.abort(), 12000)
    let mounted = true
    refreshLive(controller.signal).catch(() => {}).finally(() => {
      if (mounted) setLiveChecked(true)
      window.clearTimeout(timeout)
    })
    return () => {
      mounted = false
      window.clearTimeout(timeout)
      controller.abort()
    }
  }, [ownerSession])

  useEffect(() => {
    if (!ownerSession || view !== 'live') return
    const controller = new AbortController()
    let timer: number | undefined
    function queueRefresh() {
      const period = 15 * 60_000
      const elapsed = Date.now() % period
      // Poll near the beginning and end of a scheduling window while Live is visible.
      const offsets = [30_000, 14 * 60_000, period + 30_000]
      const next = offsets.find(offset => offset > elapsed) ?? period + 30_000
      timer = window.setTimeout(() => {
        if (!document.hidden) void refreshLive(controller.signal).catch(() => {})
        queueRefresh()
      }, next - elapsed)
    }
    function onVisibility() {
      if (!document.hidden) void refreshLive(controller.signal).catch(() => {})
    }
    document.addEventListener('visibilitychange', onVisibility)
    queueRefresh()
    return () => {
      window.clearTimeout(timer)
      controller.abort()
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [ownerSession, view])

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
    return <LandingPage checking={!signedOut && !error} error={error} denied={denied} />
  }

  const blocked = saving || error || status.engine === 'database_unavailable'

  return (
    <div className="shell">
      <DashboardNavigation live={view === 'live'} />
      <div className="workspace">
        <header className="bar flex flex-wrap items-center gap-3 px-5 py-4">
          <span className="font-semibold">{status.exchange} · {status.market}</span>
          <div className="flex flex-wrap gap-2" role="group" aria-label="Dashboard mode">
            <button type="button" className={'button ' + (liveChecked && view === 'paper' ? 'primary' : '')}
              aria-pressed={(liveChecked || !!selectedView) && view === 'paper'}
              onClick={() => setSelectedView('paper')}>Paper Trading</button>
            <button type="button" className={'button ' + (liveChecked && view === 'live' ? 'primary' : '')}
              aria-pressed={(liveChecked || !!selectedView) && view === 'live'}
              onClick={() => setSelectedView('live')}>Live Trading</button>
          </div>
          <span role="status" className={'ml-auto text-sm ' + (error ? 'negative' : 'text-(--muted)')}>
            {error ? 'API unavailable' : view === 'live' ? liveStatus?.mode.toUpperCase() : engineLabels[status.engine]}
          </span>
          <button type="button" className="button" disabled={saving} onClick={() => void update()}>Sign out</button>
        </header>
        <main id="overview" className="content">
          {!liveChecked && !selectedView ? <p role="status">Checking live trading status…</p> : view === 'live'
            ? <LiveDashboard status={liveStatus} refresh={() => void refreshLive().catch(() => setLiveStatus(undefined))} />
            : <>
          <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
            <h1 className="text-3xl font-semibold tracking-tight">Paper trading overview</h1>
            <div className="flex flex-wrap gap-2" aria-label="Trading controls">
              {(['buying', 'selling'] as const).map(side => (
                <button type="button" key={side} className="button" disabled={blocked} onClick={() => void update(side)}>
                  {status.controls[side] ? 'Stop' : 'Start'} {side === 'buying' ? 'Buying' : 'Selling'}
                </button>
              ))}
            </div>
          </div>
          {error && <p role="alert" className="negative mb-3 text-sm">Showing the last dashboard update.</p>}
          {actionError && <p role="alert" className="negative mb-3 text-sm">Action failed. Refresh before trying again.</p>}
          {status.decision && (
            <p className="panel mb-3 px-4 py-3 text-sm text-(--muted)">
              <strong className="text-(--navy)">Last buying decision</strong> {status.decision.buying.replaceAll('_', ' ')}
              {Object.entries(status.decision.selling).map(([slot, decision]) =>
                ' · Slot ' + slot + ' ' + decision.replaceAll('_', ' '))}
            </p>
          )}
          <div className="overview">
            <section className="market-card" aria-labelledby="market">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div><h2 id="market" className="secondary text-sm font-semibold">BTC/NGN midpoint</h2>
                  <p className="midpoint mt-1 text-3xl font-semibold tabular-nums">{money(quote?.mid_ngn)}</p></div>
                <button className="button" onClick={() => setAttempt(value => value + 1)}>Refresh</button>
              </div>
              <dl className="mt-4 grid grid-cols-3 gap-2 pt-3 text-sm">
                {[['Bid', quote?.bid_ngn], ['Ask', quote?.ask_ngn], ['Spread', quote?.spread_ngn]].map(([label, value]) =>
                  <div className="min-w-0" key={label}><dt>{label}</dt><dd className="metric-value font-semibold">{money(value)}</dd></div>)}
              </dl>
              <p className="secondary mt-3 text-sm">{error ? 'Last known quote' : feed ? feedLabels[feed] : 'Waiting for quote'}
                {quote?.as_of && <> · <time dateTime={quote.as_of}>{dates.format(new Date(quote.as_of))}</time></>}</p>
              {status.scheduled && <p className="secondary mt-1 text-sm">Last successful check {status.last_successful_check ? dates.format(new Date(status.last_successful_check)) : '—'}</p>}
            </section>
            <dl className="metrics">
              {[
                ['Available paper cash', money(status.cash_ngn)],
                ['Capital committed', money(status.reserved_ngn)],
                ['BTC held', status.btc_balance ? status.btc_balance + ' BTC' : '—'],
                ['Realized net profit', money(status.realized_profit_ngn)],
              ].map(([label, value]) => (
                <div key={label} className="panel min-w-0 p-4">
                  <dt className="text-sm text-(--muted)">{label}</dt>
                  <dd className={'metric-value mt-2 text-xl font-semibold ' + (label === 'Realized net profit' ? profitClass(status.realized_profit_ngn) : '')}>{value}</dd>
                </div>
              ))}
            </dl>
          </div>
          <div className="details mt-4">
            <section className="panel min-w-0 p-4" id="positions" aria-labelledby="positions-title">
              <div className="mb-3 flex flex-wrap items-center gap-3">
                <h2 className="text-lg font-semibold" id="positions-title">Position slots</h2>
                <span className="pill">{positions ? positions.length + ' / 5 occupied' : 'Ledger unavailable'}</span>
              </div>
              <ul className="positions-grid">
                {Array.from({ length: 5 }, (_, index) => {
                  const position = positions?.find(item => item.slot === index + 1)
                  return <PositionCard key={position ? 'position-' + position.id : 'slot-' + index}
                    slot={index + 1} position={position} available={!!positions} csrf={status.csrf_token}
                    onSaved={targets => setStatus(current => current && {
                      ...current, open_positions: current.open_positions?.map(item => item.id === targets.id ? { ...item, ...targets } : item),
                    })} />
                })}
              </ul>
            </section>
            <div className="settings-stack space-y-4 max-[1160px]:space-y-0">
              <CapitalAllocation status={status} onSaved={data => setStatus(current => current && { ...current, ...data })} />
              <section className="panel p-4" id="strategy">
                <h2 className="font-semibold">Dip and recovery</h2>
                <dl className="mt-2 divide-y divide-(--line) text-sm">
                  {[
                    ['Starting paper capital', money(status.capital_ngn)],
                    ['Lookback', status.lookback_minutes + ' min'],
                    ['Required pullback', percent(status.strategy?.pullback_percent)],
                    ['Required recovery', percent(status.strategy?.recovery_percent)],
                    ['Net target on new trades', percent(status.strategy?.net_target_percent)],
                    ['Fee per side', percent(status.fee_percent)],
                  ].map(([label, value]) => <div className="flex justify-between gap-2 py-2" key={label}><dt className="text-(--muted)">{label}</dt><dd className="font-semibold">{value}</dd></div>)}
                </dl>
              </section>
            </div>
          </div>
          <section className="panel mt-4 overflow-hidden" id="trades" aria-labelledby="trades-title">
            <h2 id="trades-title" className="p-4 text-lg font-semibold">Completed trades</h2>
            {trades?.length ? <div className="trade-scroll" tabIndex={0} role="region" aria-label="Recent completed trades">
              <table className="w-full text-sm">
                <thead><tr>{['Closed', 'Slot', 'BTC', 'Entry', 'Exit', 'Fees', 'Exit spread', 'Net profit'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
                <tbody>{trades.map(trade => <tr key={trade.id}>
                  <td>{dates.format(new Date(trade.closed_at))}</td><td>{trade.slot}</td><td>{trade.quantity_btc}</td>
                  <td>{money(trade.entry_ngn)}</td><td>{money(trade.exit_ngn)}</td><td>{money(trade.fees_ngn)}</td>
                  <td>{money(trade.exit_spread_ngn)}</td><td className={'font-semibold ' + profitClass(trade.profit_ngn)}>{money(trade.profit_ngn)}</td>
                </tr>)}</tbody>
              </table>
            </div> : <p className="px-4 pb-4 text-sm text-(--muted)">{trades ? 'No completed paper trades yet.' : 'Paper trade history is unavailable.'}</p>}
          </section>
          </>}
          <ExchangeConnection csrf={status.csrf_token} liveStatus={liveStatus} refreshLive={refreshLive} />
        </main>
      </div>
    </div>
  )
}

createRoot(document.getElementById('root')!).render(<App />)
