import { useEffect, useState } from 'react'

type Rules = {
  base_precision: number
  quote_precision: number
  price_precision: number
  minimum_order_ngn: string
  taker_fee_percent: string
  is_visible: boolean
}

type Readiness = {
  emergency_stopped: true
  stop_recorded_at: string | null
  last_dry_run: { checked_at: string; outcome: string; rules: Rules | null } | null
  estimate?: { estimated_notional_ngn: string; estimated_fee_reserve_ngn: string; maximum_reserved_ngn: string } | null
}

const outcomes: Record<string, string> = {
  simulation_passed: 'Estimate passed the local simulation checks. Quidax order eligibility is unverified.',
  market_visibility_unverified: 'Quidax lists BTC/NGN as hidden. Market availability remains unverified.',
  rules_unavailable: 'Quidax trading rules are unavailable or invalid.',
  exchange_not_connected: 'Connect Quidax before validating a simulated order.',
  capital_not_authorized: 'Save an authorized live capital limit first.',
  wallet_check_cooldown: 'Wait for the recent wallet check cooldown to expire.',
  wallet_unverified: 'Could not verify available Quidax funds.',
  market_data_unavailable: 'BTC/NGN depth is unavailable.',
  stale_quote: 'The order book is stale.',
  spread_limit: 'The spread exceeds the configured limit.',
  quantity_precision: 'Enter a positive BTC quantity within the reported precision.',
  price_precision: 'The order book prices exceed the reported price precision.',
  insufficient_depth: 'The order book has insufficient ask depth.',
  below_minimum_notional: 'Estimated order value is below the exchange minimum.',
  capital_limit: 'Required reserve exceeds the authorized slot budget.',
  insufficient_available_ngn: 'Available NGN is insufficient for the required reserve.',
}

const root = '/api/exchange/readiness'

export default function LiveReadiness({ csrf }: { csrf: string }) {
  const [state, setState] = useState<Readiness>()
  const [quantity, setQuantity] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    fetch(root, { cache: 'no-store', signal: controller.signal })
      .then(async response => {
        if (!response.ok) throw new Error()
        setState(await response.json())
      })
      .catch(() => { if (!controller.signal.aborted) setError('Readiness status unavailable.') })
    return () => controller.abort()
  }, [])

  async function submit(action: 'stop' | 'dry-run') {
    setBusy(true)
    setError('')
    try {
      const response = await fetch(root + '/' + action, {
        method: 'POST',
        headers: {
          'X-CSRF-Token': csrf,
          ...(action === 'dry-run' ? { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() } : {}),
        },
        body: action === 'dry-run' ? JSON.stringify({ quantity_btc: quantity }) : undefined,
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Readiness check failed.')
      setState(result)
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : 'Readiness check failed.')
    } finally {
      setBusy(false)
    }
  }

  const check = state?.last_dry_run
  return (
    <section aria-labelledby="live-readiness-title">
      <h3 id="live-readiness-title">Live Trading Readiness</h3>
      <p><strong>Simulation only</strong> · Live execution status appears above.</p>
      <p>Dry-runs estimate a single BTC/NGN buy against one of the five authorized slots. No order is submitted or funds reserved.</p>
      {state?.stop_recorded_at
        ? <p>Stop recorded {new Date(state.stop_recorded_at).toLocaleString()}</p>
        : <button type="button" className="button" disabled={busy || !state} onClick={() => void submit('stop')}>Record Emergency Stop</button>}
      <form className="exchange-form" onSubmit={event => {
        event.preventDefault()
        void submit('dry-run')
      }}>
        <label htmlFor="dry-run-quantity">Simulated quantity (BTC)</label>
        <input id="dry-run-quantity" value={quantity} onChange={event => setQuantity(event.target.value)}
          inputMode="decimal" pattern="[0-9]{1,8}([.][0-9]{1,18})?" required disabled={busy} />
        <button className="button primary" type="submit" disabled={busy || !state}>Validate Simulated Buy</button>
      </form>
      {busy && <p role="status">Checking readiness…</p>}
      {error && <p role="alert">{error}</p>}
      {check && <div role="status">
        <p>{outcomes[check.outcome] ?? 'Readiness check could not be completed.'} {new Date(check.checked_at).toLocaleString()}</p>
        {check.rules && <p>Quidax rules · Estimated minimum ₦{check.rules.minimum_order_ngn} · BTC precision {check.rules.base_precision}
          {' · NGN precision '}{check.rules.quote_precision} · Price precision {check.rules.price_precision}
          {' · Published taker fee '}{check.rules.taker_fee_percent}%</p>}
        {check.rules?.is_visible === false && <p>Quidax reports this market as not visible. Its order eligibility is unverified.</p>}
        {state?.estimate && <p>Estimated order value ₦{state.estimate.estimated_notional_ngn}
          {' · Fee reserve ₦'}{state.estimate.estimated_fee_reserve_ngn}
          {' · Maximum reserve ₦'}{state.estimate.maximum_reserved_ngn}</p>}
      </div>}
    </section>
  )
}
