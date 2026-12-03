import LiveTrading, { type LiveStatus } from "./LiveTrading"
import LiveReadiness from "./LiveReadiness"
import { useEffect, useState, type FormEvent } from 'react'

type Snapshot = {
  connected: boolean
  status: string
  balances: Record<string, string> | null
  last_synced_at: string | null
  live_capital_ngn: string | null
  position_budget_ngn: string | null
  position_count: number
}

const ngn = new Intl.NumberFormat('en-NG', { style: 'currency', currency: 'NGN' })

export default function ExchangeConnection({ csrf, liveStatus, refreshLive }: {
  csrf: string; liveStatus?: LiveStatus; refreshLive: () => Promise<void>
}) {
  const [data, setData] = useState<Snapshot>()
  const [busy, setBusy] = useState(false)
  const [editing, setEditing] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState(false)
  const [amount, setAmount] = useState('')

  async function read() {
    const response = await fetch('/api/exchange', { cache: 'no-store' })
    if (!response.ok) throw new Error('Exchange status unavailable')
    return await response.json() as Snapshot
  }

  useEffect(() => {
    let active = true
    read().then(snapshot => {
      if (active) {
        setData(snapshot)
        setAmount(snapshot.live_capital_ngn ?? '')
      }
    }).catch(() => {
      if (active) {
        setError(true)
        setMessage('Exchange status unavailable')
      }
    })
    return () => { active = false }
  }, [])

  async function change(path: string, method: string, success: string, body?: object) {
    if (busy) return
    setBusy(true)
    setMessage('')
    setError(false)
    try {
      const response = await fetch('/api/exchange' + path, {
        method,
        headers: { 'X-CSRF-Token': csrf, 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Exchange request failed')
      setData(result)
      void refreshLive().catch(() => {})
      if (path !== '/balances') setAmount(result.live_capital_ngn ?? '')
      setEditing(false)
      setMessage(success)
    } catch (problem) {
      setError(true)
      setMessage(problem instanceof Error ? problem.message : 'Exchange request failed')
      if (path === '/balances') {
        try { setData(await read()) } catch { /* Keep the displayed snapshot. */ }
      }
    } finally {
      setBusy(false)
    }
  }

  function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const key = new FormData(form).get('api_key')
    form.reset()
    void change('/credentials', 'PUT', 'Quidax wallet access verified.', { api_key: key })
  }

  const preview = Math.floor(Number(amount) * 100 / 5) / 100
  return (
    <section id="exchange" className="panel exchange-panel" aria-labelledby="exchange-title">
      <div className="exchange-heading">
        <div><h2 id="exchange-title">Exchange Connection</h2><strong>Quidax</strong></div>
        <span>Quidax Spot</span>
      </div>
      <p>Your funds remain in your Quidax account. BTC Auto Trader is designed to trade only within the capital you authorize.</p>
      <p>Wallet balances are read-only. Live order controls are shown separately below.</p>
      {data ? <>
        <p><strong>Connection status</strong> {data.status.replaceAll('_', ' ')}</p>
        {(!data.connected || editing) && (
          <form onSubmit={connect} className="exchange-form" autoComplete="off">
            <label htmlFor="quidax-key">Quidax API secret key</label>
            <input id="quidax-key" name="api_key" type="password" autoComplete="new-password" required maxLength={512} disabled={busy} />
            <button className="button primary" type="submit" disabled={busy}>Validate Connection</button>
            {editing && <button className="button" type="button" onClick={() => setEditing(false)} disabled={busy}>Cancel</button>}
          </form>
        )}
        {data.connected && <>
          <dl className="exchange-balances">
            <div><dt>Available NGN</dt><dd>{data.balances ? ngn.format(Number(data.balances.ngn_available)) : '—'}</dd></div>
            <div><dt>Available BTC</dt><dd>{data.balances?.btc_available ?? '—'}</dd></div>
            <div><dt>Locked NGN</dt><dd>{data.balances ? ngn.format(Number(data.balances.ngn_locked)) : '—'}</dd></div>
            <div><dt>Locked BTC</dt><dd>{data.balances?.btc_locked ?? '—'}</dd></div>
          </dl>
          <p>Last successful synchronization {data.last_synced_at ? new Date(data.last_synced_at).toLocaleString() : '—'}</p>
          <div className="exchange-actions">
            <button className="button" onClick={() => void change('/balances', 'POST', 'Balances synchronized.')} disabled={busy}>Sync Balances</button>
            {!editing && <button className="button" onClick={() => setEditing(true)} disabled={busy}>Replace Credentials</button>}
            <button className="button" onClick={() => void change('/credentials', 'DELETE', 'Quidax disconnected. Revoke the key in Quidax if it is no longer needed.')} disabled={busy}>Disconnect</button>
          </div>
          <form className="exchange-form" onSubmit={event => {
            event.preventDefault()
            void change('/live-capital', 'PUT', 'Live capital limit saved.', { amount_ngn: amount })
          }}>
            <label htmlFor="live-capital">Authorized live-trading capital (NGN)</label>
            <input id="live-capital" type="text" inputMode="decimal" pattern="[0-9]{1,12}([.][0-9]{1,2})?" required value={amount} onChange={event => setAmount(event.target.value)} disabled={busy} />
            <p>{data.position_count} positions · {Number.isFinite(preview) && amount ? ngn.format(preview) : '—'} per position</p>
            <p>Minimum {ngn.format(20000)}. Saving sets the live spending ceiling. Funds stay in Quidax.</p>
            <button className="button primary" type="submit" disabled={busy}>Save Live Capital Limit</button>
          </form>
        </>}
      </> : !message && <p role="status">Checking exchange status…</p>}
      {busy && <p role="status">Checking exchange settings…</p>}
      {message && <p role={error ? 'alert' : 'status'}>{message}</p>}
      <LiveTrading csrf={csrf} status={liveStatus} refresh={refreshLive} />
      <LiveReadiness csrf={csrf} />
    </section>
  )
}
