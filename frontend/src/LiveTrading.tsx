import { useState } from 'react'

export type LiveStatus = {
  enabled: boolean
  stopped: boolean
  mode: "disabled" | "stopped" | "active" | "recovering" | "degraded"
  authorized_capital_ngn: string
  slot_budget_ngn: string
  activation_blockers: string[]
  estimated_fee_percent?: string
  last_order_error?: string | null
  last_order_error_category?: string | null
  reserved_capital_ngn?: string
  available_capital_ngn?: string
  last_quidax_sync_at?: string | null
  recovery?: { outcome: string; candidate_id?: string | null; executed_quantity?: string | null; order_id?: string } | null
  position_limit?: number
  btc_held?: string
  committed_capital_ngn?: string
  realized_profit_ngn?: string
  last_live_schedule_slot?: string | null
  last_schedule_check?: { scheduled_at: string; checked_at: string; last_success_at?: string | null; paper_result: string; live_result: string } | null
  positions: { slot: number; quantity: string; cost: string; average_entry_ngn?: string | null;
    indicative_sell_target_ngn?: string | null }[]
  orders: { id: string; exchange_id: string | null; slot: number; side: string; state: string;
    quantity: string; limit_price: string; created_at?: string; warning: string | null; realized_profit: string | null }[]
}

export const orderErrors: Record<string, string> = {
  order_unauthorized: 'Quidax rejected the API credential (401). Verify or replace the saved key before reactivating.',
  order_forbidden: 'Quidax denied the order (403). Check BTC/NGN order permission and the key IP policy before reactivating.',
  submission_uncertain: 'Submission outcome is uncertain. The bot is checking Quidax history without retrying the order.',
  fee_unverified: 'Quidax did not provide a verifiable NGN fee for each fill. Trading is stopped pending reconciliation.',
  reconciliation_blocked: 'Quidax settlement could not be verified. Check the exchange order and fills.',
  reconciled_over_reserve: 'Actual buy cost exceeded its estimated reserve. Review the fees and capital before reactivating.',
}
const root = '/api/exchange/live'
const confirm = 'ENABLE REAL MONEY TRADING'

export default function LiveTrading({ csrf, status, refresh }: {
  csrf: string; status?: LiveStatus; refresh: () => Promise<void>
}) {
  const [confirmation, setConfirmation] = useState('')
  const [orderId, setOrderId] = useState('')
  const [recovery, setRecovery] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  async function change(action: 'activate' | 'stop' | 'recover', body?: object) {
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch(root + '/' + action, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: body ? JSON.stringify(body) : undefined,
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Live control unavailable.')
      setConfirmation('')
      setOrderId('')
      setRecovery('')
      setMessage(action === 'activate' ? 'Live trading enabled.' : action === 'stop'
        ? 'Live trading stopped.' : 'Order reconciled. Live trading remains stopped.')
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
        <button className="button" type="button" disabled={busy} onClick={() => void change('stop')}>Emergency Stop Live Trading</button>
        <button className="button" type="button" disabled={busy}
          onClick={() => void refresh().catch(() => setMessage('Live status unavailable.'))}>Refresh Live Status</button>
        {status.mode !== 'active' && blockers.length > 0 && (
          <ul>{blockers.map(blocker => <li key={blocker}>{blocker}</li>)}</ul>
        )}
        {status.estimated_fee_percent != null && <p>Estimated spot fee {status.estimated_fee_percent}% per side. Settlement uses actual Quidax fees.</p>}
        {status.last_order_error && <p role="alert">{orderErrors[status.last_order_error] ?? 'Live order requires review.'}</p>}
        {status.mode !== 'active' && unresolved && <form className="exchange-form" onSubmit={event => {
          event.preventDefault()
          if (recovery === recoveryPhrase) void change('recover', {
            claim_id: unresolved.id, exchange_id: orderId.trim(), confirmation: recovery,
          })
        }}>
          {status.recovery?.candidate_id && <p>Possible Quidax order {status.recovery.candidate_id}. Confirm its identity before using it.</p>}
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
