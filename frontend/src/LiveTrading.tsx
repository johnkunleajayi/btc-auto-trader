import { useEffect, useState } from 'react'

type LiveStatus = {
  enabled: boolean
  stopped: boolean
  mode: "disabled" | "stopped" | "active"
  authorized_capital_ngn: string
  slot_budget_ngn: string
  activation_blockers: string[]
  permission_attested: boolean
  verified_max_fee_percent: string | null
  positions: { slot: number; quantity: string; cost: string }[]
  orders: { id: string; exchange_id: string | null; slot: number; side: string; state: string;
    quantity: string; limit_price: string; warning: string | null; realized_profit: string | null }[]
}

const root = '/api/exchange/live'
const permissionPhrase = 'I CONFIRMED BTC/NGN ORDER PERMISSION'
const feePhrase = 'I CONFIRMED THE MAXIMUM NGN SPOT FEE'
const confirm = 'ENABLE REAL MONEY TRADING'
const money = new Intl.NumberFormat('en-NG', { style: 'currency', currency: 'NGN' })

export default function LiveTrading({ csrf }: { csrf: string }) {
  const [status, setStatus] = useState<LiveStatus>()
  const [confirmation, setConfirmation] = useState('')
  const [orderId, setOrderId] = useState('')
  const [recovery, setRecovery] = useState('')
  const [permission, setPermission] = useState(false)
  const [confirmedFee, setConfirmedFee] = useState(false)
  const [fee, setFee] = useState('')
  const [buyOrder, setBuyOrder] = useState('')
  const [sellOrder, setSellOrder] = useState('')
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

  async function change(action: 'activate' | 'stop' | 'recover' | 'preflight/permission' | 'preflight/fees', body?: object) {
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch(root + '/' + action, {
        method: action === 'preflight/fees' ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: body ? JSON.stringify(body) : undefined,
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Live control unavailable.')
      setConfirmation('')
      setOrderId('')
      setRecovery('')
      if (action === 'activate' || action === 'stop') {
        setStatus(current => current && { ...current, ...result, mode: action === 'activate' ? 'active' : 'stopped' })
      }
      setMessage(action === 'activate' ? 'Live trading enabled.' : action === 'stop'
        ? 'Live trading stopped.' : action === 'recover' ? 'Order reconciled. Live trading remains stopped.'
          : action === 'preflight/permission' ? 'Owner attestation saved. Quidax write access remains independently attested.'
            : 'NGN fee ceiling and fill evidence saved. Live settings were not activated.')
      try { await refresh() } catch { setMessage('Action saved. Refresh failed. Check live status again.') }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Live control unavailable.')
    } finally {
      setBusy(false)
    }
  }

  const unresolved = status?.orders.find(order => !order.exchange_id && ['claimed', 'unknown'].includes(order.state))
  const blockers = status?.activation_blockers ?? []
  const recoveryPhrase = 'I VERIFIED THIS EXACT ORDER IN QUIDAX'
  return (
    <section aria-labelledby="live-trading-title">
      <h3 id="live-trading-title">Live Trading · Real Money</h3>
      <p><strong>{status?.mode?.toUpperCase() ?? 'Status unavailable'}</strong></p>
      <p>Live positions and orders use your Quidax account and are separate from Paper Trading. Limit orders can remain open at Quidax after a stop. Check outstanding orders directly on Quidax.</p>
      {status && <>
        <p>Authorized live capital <strong>{status.authorized_capital_ngn == null ? '—' : money.format(Number(status.authorized_capital_ngn))}</strong>
          {' · Per slot '}{status.slot_budget_ngn == null ? '—' : money.format(Number(status.slot_budget_ngn))}</p>
        <p>{status.positions.length} / 5 live positions</p>
        {status.positions.map(position => <p key={position.slot}>Slot {position.slot}: {position.quantity} BTC · {money.format(Number(position.cost))} committed</p>)}
        {status.orders.map(order => <div key={order.id}>
          <p>Slot {order.slot} · {order.side} · {order.state} · {order.quantity} BTC
            {' · Limit '}{money.format(Number(order.limit_price))}
            {order.exchange_id && ' · Quidax ID ' + order.exchange_id}
            {order.realized_profit !== null && ' · Net ' + money.format(Number(order.realized_profit))}</p>
          {order.warning && <p role="status">{order.warning}</p>}
        </div>)}
        <button className="button" type="button" disabled={busy} onClick={() => void change('stop')}>Emergency Stop Live Trading</button>
        <button className="button" type="button" disabled={busy}
          onClick={() => void refresh().catch(() => setMessage('Live status unavailable.'))}>Refresh Live Status</button>
        {status.mode !== 'active' && blockers.length > 0 && (
          <ul>{blockers.map(blocker => <li key={blocker}>{blocker}</li>)}</ul>
        )}
        {status.mode && status.mode !== 'active' && typeof status.permission_attested === 'boolean' && (
          <section aria-labelledby="activation-preflight-title">
            <h4 id="activation-preflight-title">Live Activation Preflight</h4>
            <p>Order-write permission · {status.permission_attested ? 'Owner attested' : 'Attestation required'}</p>
            {!status.permission_attested && <form className="exchange-form" onSubmit={event => {
              event.preventDefault()
              if (permission) void change('preflight/permission', { confirmation: permissionPhrase })
            }}>
              <label><input type="checkbox" checked={permission} disabled={busy}
                onChange={event => setPermission(event.target.checked)} />
                I confirmed outside this app that the saved key can place BTC/NGN orders.</label>
              <button className="button" disabled={busy || !permission}>Save Permission Attestation</button>
            </form>}
            <p>Verified maximum NGN spot fee · {status.verified_max_fee_percent == null ? 'Evidence required'
              : status.verified_max_fee_percent + '%'}</p>
            <form className="exchange-form" onSubmit={event => {
              event.preventDefault()
              if (confirmedFee) void change('preflight/fees', {
                confirmation: feePhrase, fee_percent: fee.trim(),
                buy_order_id: buyOrder.trim(), sell_order_id: sellOrder.trim(),
              })
            }}>
              <p>Use two existing filled terminal BTC/NGN limit orders to check the fees Quidax actually returned.</p>
              <label htmlFor="live-fee-percent">Confirmed maximum fee (%)</label>
              <input id="live-fee-percent" value={fee} onChange={event => setFee(event.target.value)}
                inputMode="decimal" pattern="[0-9]{1,2}([.][0-9]{1,6})?" required disabled={busy} />
              <label htmlFor="live-buy-evidence">Filled buy order ID</label>
              <input id="live-buy-evidence" value={buyOrder} onChange={event => setBuyOrder(event.target.value)}
                maxLength={128} required autoComplete="off" disabled={busy} />
              <label htmlFor="live-sell-evidence">Filled sell order ID</label>
              <input id="live-sell-evidence" value={sellOrder} onChange={event => setSellOrder(event.target.value)}
                maxLength={128} required autoComplete="off" disabled={busy} />
              <label><input type="checkbox" checked={confirmedFee} disabled={busy}
                onChange={event => setConfirmedFee(event.target.checked)} />
                I confirmed this fee ceiling and NGN fee currency with Quidax.</label>
              <button className="button" disabled={busy || !confirmedFee}>Verify and Save Fee Ceiling</button>
            </form>
          </section>
        )}
        {status.mode !== 'active' && unresolved && <form className="exchange-form" onSubmit={event => {
          event.preventDefault()
          if (recovery === recoveryPhrase) void change('recover', {
            claim_id: unresolved.id, exchange_id: orderId.trim(), confirmation: recovery,
          })
        }}>
          <label htmlFor="live-recovery-id">Verified terminal Quidax order ID for slot {unresolved.slot}</label>
          <input id="live-recovery-id" value={orderId} onChange={event => setOrderId(event.target.value)}
            required maxLength={128} autoComplete="off" disabled={busy} />
          <label htmlFor="live-recovery-confirm">After checking the exact order in Quidax, type {recoveryPhrase}.</label>
          <input id="live-recovery-confirm" value={recovery} onChange={event => setRecovery(event.target.value)}
            autoComplete="off" disabled={busy} />
          <button className="button" disabled={busy || recovery !== recoveryPhrase || !orderId.trim()}>
            Reconcile Existing Order
          </button>
        </form>}
        {status.mode && status.mode !== 'active' && blockers.length === 0 && <form className="exchange-form" onSubmit={event => {
          event.preventDefault()
          if (confirmation === confirm) void change('activate', { confirmation })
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
