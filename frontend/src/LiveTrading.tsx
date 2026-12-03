import { useEffect, useState } from 'react'

type LiveStatus = {
  enabled: boolean
  stopped: boolean
  positions: { slot: number; quantity: string; cost: string }[]
  orders: { slot: number; side: string; state: string; realized_profit: string | null }[]
}

const root = '/api/exchange/live'
const confirm = 'ENABLE REAL MONEY TRADING'
const money = new Intl.NumberFormat('en-NG', { style: 'currency', currency: 'NGN' })

export default function LiveTrading({ csrf }: { csrf: string }) {
  const [status, setStatus] = useState<LiveStatus>()
  const [confirmation, setConfirmation] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  async function refresh(signal?: AbortSignal) {
    const response = await fetch(root, { cache: 'no-store', signal })
    if (!response.ok) throw new Error('Live status unavailable.')
    setStatus(await response.json())
  }

  useEffect(() => {
    const controller = new AbortController()
    refresh(controller.signal).catch(() => {
      if (!controller.signal.aborted) setMessage('Live status unavailable.')
    })
    return () => controller.abort()
  }, [])

  async function change(enable: boolean) {
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch(root + (enable ? '/activate' : '/stop'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: enable ? JSON.stringify({ confirmation }) : undefined,
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Live control unavailable.')
      setConfirmation('')
      setStatus(current => current && { ...current, ...result })
      setMessage(enable ? 'Live trading enabled.' : 'Live trading stopped.')
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Live control unavailable.')
    } finally {
      setBusy(false)
    }
  }

  const outstanding = status?.orders.some(order => ['claimed', 'submitted', 'unknown'].includes(order.state))
  return (
    <section aria-labelledby="live-trading-title">
      <h3 id="live-trading-title">Live Trading · Real Money</h3>
      <p><strong>{!status ? 'Status unavailable' : status.stopped ? 'STOPPED' : 'ENABLED'}</strong></p>
      <p>Live positions and orders use your Quidax account and are separate from Paper Trading. Limit orders can remain open at Quidax after a stop. Check outstanding orders directly on Quidax.</p>
      {status && <>
        <p>{status.positions.length} / 5 live positions</p>
        {status.positions.map(position => <p key={position.slot}>Slot {position.slot}: {position.quantity} BTC · {money.format(Number(position.cost))} committed</p>)}
        {status.orders.map((order, index) => <p key={index}>Slot {order.slot} · {order.side} · {order.state}
          {order.realized_profit !== null && ' · Net ' + money.format(Number(order.realized_profit))}</p>)}
        <button className="button" type="button" disabled={busy} onClick={() => void change(false)}>Emergency Stop Live Trading</button>
        <button className="button" type="button" disabled={busy}
          onClick={() => void refresh().catch(() => setMessage('Live status unavailable.'))}>Refresh Live Status</button>
        {status.stopped && !outstanding && <form className="exchange-form" onSubmit={event => {
          event.preventDefault()
          if (confirmation === confirm) void change(true)
        }}>
          <label htmlFor="live-confirmation">Type {confirm} to authorize real orders and accept the risk of loss.</label>
          <input id="live-confirmation" value={confirmation} autoComplete="off"
            onChange={event => setConfirmation(event.target.value)} disabled={busy} />
          <button className="button" type="submit" disabled={busy || confirmation !== confirm}>Activate Live Trading</button>
        </form>}
      </>}
      {message && <p role="status">{message}</p>}
    </section>
  )
}
