import { orderErrors, type LiveStatus } from './LiveTrading'

const naira = new Intl.NumberFormat('en-NG', { style: 'currency', currency: 'NGN' })
const dates = new Intl.DateTimeFormat('en-NG', { dateStyle: 'medium', timeStyle: 'short' })

const scheduleDates = new Intl.DateTimeFormat('en-NG', {
  dateStyle: 'medium', timeStyle: 'medium', timeZone: 'Africa/Lagos',
})
const scheduleOutcomes: Record<string, string> = {
  no_signal: 'No entry signal',
  no_order: 'No eligible order',
  unsuitable_quote: 'Quote missing, stale, or outside spread limit',
  exchange_unavailable: 'Quidax rules or balance lookup failed',
  market_unavailable: 'Quidax depth unavailable',
  unsuitable_market: 'Quote outside paper trading safeguards',
  paper_failed: 'Paper evaluation failed before live evaluation',
  database_unavailable: 'Database unavailable',
  evaluation_failed: 'Evaluation failed',
  disabled: 'Live trading stopped or disabled',
  open_at_exchange: 'Waiting for an open Quidax order',
  processed: 'Paper evaluation completed',
}
const failedOutcomes = new Set([
  'unsuitable_quote', 'exchange_unavailable', 'market_unavailable', 'unsuitable_market', 'paper_failed',
  'database_unavailable', 'evaluation_failed', 'account_unverified', 'strategy_unavailable',
  'submission_uncertain', 'reconciliation_blocked', 'fee_unverified', 'order_rejected', 'reconciled_over_reserve',
])
function outcome(value: string) {
  return scheduleOutcomes[value] ?? value.replaceAll('_', ' ')
}

function money(value?: string | null) {
  return value == null ? '—' : naira.format(Number(value))
}

function btc(value: string) {
  return value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '') + ' BTC'
}

export default function LiveDashboard({ status, refresh }: { status?: LiveStatus; refresh: () => void }) {
  const limit = status?.position_limit ?? 5
  const trades = status?.orders.filter(order => order.state === 'settled' && order.realized_profit !== null)
  return (
    <>
      <section className="panel p-4 mb-4" aria-labelledby="live-overview-title">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 id="live-overview-title" className="text-3xl font-semibold tracking-tight">Live trading overview</h1>
            <p className="text-sm text-(--muted)">Real-money BTC/NGN · {status?.mode.toUpperCase() ?? 'Status unavailable'}</p>
          </div>
          <button type="button" className="button" onClick={refresh}>Refresh live data</button>
        </div>
        {!status && <p role="status" className="mt-3">Live ledger unavailable. Refresh to try again.</p>}
        <dl className="mt-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {[
            ['Authorized live capital', money(status?.authorized_capital_ngn)],
            ['Reserved by pending orders', money(status?.reserved_capital_ngn)],
            ['Uncommitted authorized capital', money(status?.available_capital_ngn)],
            ['Committed position capital', money(status?.committed_capital_ngn)],
            ['BTC held in live positions', status?.btc_held != null ? btc(status.btc_held) : '—'],
            ['Realized live P&L', money(status?.realized_profit_ngn)],
          ].map(([label, value]) => (
            <div key={label} className="panel min-w-0 p-4">
              <dt className="text-sm text-(--muted)">{label}</dt>
              <dd className="metric-value mt-1 text-xl font-semibold">{value}</dd>
            </div>
          ))}
        </dl>
        {status?.last_schedule_check ? <div className="mt-3 text-sm text-(--muted)">
          <p>Last scheduled slot {scheduleDates.format(new Date(status.last_schedule_check.scheduled_at))} WAT
            {' · Checked '}{scheduleDates.format(new Date(status.last_schedule_check.checked_at))} WAT</p>
          <p role={failedOutcomes.has(status.last_schedule_check.paper_result) || failedOutcomes.has(status.last_schedule_check.live_result)
            ? 'alert' : 'status'}>
            Paper: {outcome(status.last_schedule_check.paper_result)} · Live: {outcome(status.last_schedule_check.live_result)}
          </p>
          {status.last_schedule_check.last_success_at && <p>Last successful live evaluation {scheduleDates.format(new Date(status.last_schedule_check.last_success_at))} WAT</p>}
          {status.last_quidax_sync_at && <p>Last successful live balance and rules sync {scheduleDates.format(new Date(status.last_quidax_sync_at))} WAT</p>}
          {status.recovery && <p>Reconciliation: {outcome(status.recovery.outcome)}</p>}
        </div> : <p className="mt-3 text-sm text-(--muted)">Last recorded live evaluation slot {status?.last_live_schedule_slot
          ? scheduleDates.format(new Date(status.last_live_schedule_slot)) + ' WAT' : '—'}</p>}
        {status?.last_order_error && <p className="negative mt-2" role="alert">{orderErrors[status.last_order_error] ?? 'Live execution requires review.'}{status.last_order_error_category ? ' · ' + outcome(status.last_order_error_category) : ''} <a href="#exchange">View exchange details</a></p>}
      </section>
      <div className="details mt-4">
        <section className="panel min-w-0 p-4" id="positions" aria-labelledby="live-positions-title">
          <div className="mb-3 flex flex-wrap items-center gap-3">
            <h2 className="text-lg font-semibold" id="live-positions-title">Live position slots</h2>
            <span className="pill">{status ? `${status.positions.length}/${limit} occupied` : 'Ledger unavailable'}</span>
          </div>
          <ul className="positions-grid">
            {Array.from({ length: limit }, (_, index) => {
              const slot = index + 1
              const position = status?.positions.find(row => row.slot === slot)
              const pending = status?.orders.some(row => row.slot === slot && ['claimed', 'submitted', 'unknown'].includes(row.state))
              return <li className="position" key={slot}>
                <div className="position-heading">
                  <h3>Position {slot}</h3>
                  <span className={'pill ' + (position ? 'open' : '')}>
                    {!status ? 'Unavailable' : pending ? 'Order pending' : position ? 'Open' : 'Available'}
                  </span>
                </div>
                {position && <>
                  <p className="position-quantity">{btc(position.quantity)}</p>
                  <dl className="position-values">
                    <div><dt>Average entry price</dt><dd>{money(position.average_entry_ngn)}</dd></div>
                    <div><dt>Indicative automatic sell target</dt><dd>{money(position.indicative_sell_target_ngn)}</dd></div>
                    <div><dt>Committed capital</dt><dd>{money(position.cost)}</dd></div>
                  </dl>
                </>}
              </li>
            })}
          </ul>
        </section>
        <section id="capital" className="panel p-4" aria-labelledby="live-capital-title">
          <h2 id="live-capital-title" className="font-semibold">Live capital allocation</h2>
          <dl className="position-values mt-2">
            <div><dt>Authorized capital</dt><dd>{money(status?.authorized_capital_ngn)}</dd></div>
            <div><dt>Budget per slot</dt><dd>{money(status?.slot_budget_ngn)}</dd></div>
          </dl>
          <a className="button mt-3" href="#live-capital">Manage live allocation</a>
        </section>
      </div>
      <section id="trades" className="panel mt-4 overflow-hidden" aria-labelledby="live-history-title">
        <h2 id="live-history-title" className="p-4 text-lg font-semibold">Live orders and trade history</h2>
        {status?.orders.length ? <div className="trade-scroll" tabIndex={0} role="region" aria-label="Recent live orders">
          <table className="w-full text-sm">
            <thead><tr>{['Created', 'Slot', 'Side', 'Status', 'BTC ordered', 'BTC observed filled', 'Limit price', 'Quidax order', 'Realized P&L'].map(label =>
              <th scope="col" key={label}>{label}</th>)}</tr></thead>
            <tbody>{status.orders.map(order => <tr key={order.id}>
              <td>{order.created_at ? dates.format(new Date(order.created_at)) : '—'}</td>
              <td>{order.slot}</td><td>{order.side}</td><td>{order.state}</td>
              <td>{btc(order.quantity)}</td><td>{status.recovery?.order_id === order.id && status.recovery?.executed_quantity != null ? btc(status.recovery.executed_quantity) : '—'}</td><td>{money(order.limit_price)}</td><td>{order.exchange_id ?? '—'}</td>
              <td>{money(order.realized_profit)}</td>
            </tr>)}</tbody>
          </table>
        </div> : <p className="px-4 pb-4 text-sm text-(--muted)">{status ? 'No live orders yet.' : 'Live order history unavailable.'}</p>}
        {status && !trades?.length && <p className="px-4 pb-4 text-sm text-(--muted)">No completed live sales in recent history.</p>}
      </section>
    </>
  )
}
