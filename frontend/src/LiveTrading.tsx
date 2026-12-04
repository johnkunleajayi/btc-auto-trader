import { useState } from 'react'

export type LiveStatus = {
  enabled: boolean
  stopped: boolean
  mode: "disabled" | "stopped" | "active" | "recovering" | "degraded"
  authorized_capital_ngn: string
  slot_budget_ngn: string
  activation_blockers: string[]
  activation_acknowledgement_claim_id?: string | null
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
  cash_ngn?: string | null
  controls?: Record<'buying' | 'selling', boolean>
  lookback_minutes?: number
  quote?: { status: 'fresh'; as_of: string; stale_after_seconds: number;
    mid_ngn: string; bid_ngn: string; ask_ngn: string; spread_ngn: string } | null
  strategy?: { pullback_percent: string; recovery_percent: string; net_target_percent: string }
  trades?: { id: string; slot: number; quantity_btc: string; entry_ngn: string | null; exit_ngn: string;
    fees_ngn: string | null; fees_btc?: string | null; exit_spread_ngn: string | null; profit_ngn: string; closed_at: string }[]
  positions: { opening_order_id?: string | null; entry_fees?: Record<string, string> | null; custom_target_ngn?: string | null;
    original_target_ngn?: string | null; effective_target_ngn?: string | null; slot: number; quantity: string; cost: string; average_entry_ngn?: string | null;
    indicative_sell_target_ngn?: string | null }[]
  orders: { id: string; exchange_id: string | null; slot: number; side: string; state: string; execution_verified?: boolean;
    quantity: string; limit_price: string; created_at?: string; warning: string | null; realized_profit: string | null }[]
}

const root = '/api/exchange/live'
const confirm = 'ENABLE REAL MONEY TRADING'

export function liveTradingLabel(status?: LiveStatus) {
  if (status?.mode === 'active') return status.controls && !status.controls.buying && !status.controls.selling ? 'Paused' : 'Running'
  if (status?.mode === 'recovering' || status?.mode === 'degraded' || status?.last_order_error) return 'Attention Required'
  return status ? 'Paused' : 'Unavailable'
}

export default function LiveTrading({ csrf, status, refresh }: {
  csrf: string; status?: LiveStatus; refresh: () => Promise<void>
}) {
  const [confirmation, setConfirmation] = useState('')
  const [acknowledged, setAcknowledged] = useState(false)
  const incident = status?.activation_acknowledgement_claim_id
  const canActivate = confirmation === confirm && (!incident || acknowledged)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  async function change(action: 'activate' | 'stop') {
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch(root + '/' + action, {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrf, 'Content-Type': 'application/json' },
        body: action === 'activate' ? JSON.stringify({ confirmation, acknowledged_claim: incident && acknowledged ? incident : undefined }) : undefined,
      })
      if (!response.ok) {
        const result = await response.json()
        throw new Error(typeof result.detail === 'string' ? result.detail : 'Live settings could not be saved.')
      }
      setConfirmation('')
      setAcknowledged(false)
      await refresh()
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Live settings unavailable.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section aria-labelledby="live-trading-title">
      <h3 id="live-trading-title">Live Trading</h3>
      <p>Trading Status: <strong>{liveTradingLabel(status)}</strong></p>
      {status?.stopped && status.activation_blockers.length > 0 &&
        <ul className="mt-2 list-disc pl-5 text-sm">{status.activation_blockers.map(blocker =>
          <li key={blocker}>{blocker}</li>)}</ul>}
      {status?.mode === 'recovering' && <p>The bot is checking an existing order before placing another.</p>}
      {status?.enabled && <button className="button" type="button" disabled={busy}
        onClick={() => void change('stop')}>Pause Live Trading</button>}
      {status && status.mode !== 'active' && !status.activation_blockers.length && (
        <form className="exchange-form" onSubmit={event => {
          event.preventDefault()
          if (canActivate) void change('activate')
        }}>
          <label htmlFor="live-confirmation">Type {confirm} to {status.mode === 'disabled' ? 'activate' : 'resume'} real-money trading.</label>
          <input id="live-confirmation" value={confirmation} autoComplete="off"
            onChange={event => setConfirmation(event.target.value)} disabled={busy} />
          {incident && <label className="flex items-start gap-2">
            <input type="checkbox" checked={acknowledged} onChange={event => setAcknowledged(event.target.checked)} disabled={busy} />
            <span>I understand Quidax may have accepted or filled the earlier Slot 1 order, and I authorize live trading to proceed.</span>
          </label>}
          <button className="button" disabled={busy || !canActivate}>
            {status.mode === 'disabled' ? 'Activate Live Trading' : 'Resume Live Trading'}
          </button>
        </form>
      )}
      {message && <p role="alert">{message}</p>}
    </section>
  )
}
