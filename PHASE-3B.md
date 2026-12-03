# Phase 3B live trading readiness

Only GET requests reach Quidax. Exchange-wallet reads use the verified owner's saved credential. The readiness endpoints read current market rules and, when eligible, wallet balances and market depth. A simulated buy estimates one of five equally funded slots using Decimal depth arithmetic and reserves the published spot taker fee against the worst consumed ask. It does not consume a slot or persist financial data. Phase 3B has no live commitments. The emergency stop is always STOPPED, with an idempotent owner acknowledgement stored in PostgreSQL. There is no activation endpoint or live execution path.

On 2026-12-03 the public Exchange API markets response listed BTC/NGN at eight BTC decimals, two NGN decimals, whole-NGN price, minimum order size 1250, and is_visible=false. The public endpoint does not specify the units of minimum_order_size in its prose. The dry-run treats this as a quote-notional estimate using the quote-fiat convention in the published precision guide. A false visibility flag is displayed as metadata. Fresh public market data can still support a read-only estimate, and such a result never certifies order eligibility. The older precision guide reports different sizing values, and the published fee is not account-specific. Confirm current rule units, tradability, applicable fees and fee currency with Quidax before live execution.

- [Markets endpoint](https://docs.quidax.io/reference/list-api)
- [Order precision guide](https://docs.quidax.io/docs/order-precision)
- [Published spot fees](https://support.quidax.io/hc/en-us/articles/360016166012-What-fees-does-Quidax-charge)
- [Order reference](https://docs.quidax.io/reference/create-a-sell-or-buy-order)

## Future execution contract

Before any future submission, persist a unique owner/intent key and reserve the slot, funds and worst-case fees under an account row lock. Atomically check the stop and account authorization. Submitted, partial and unknown intents keep their slot and unspent reserve until independently reconciled. Persist individual exchange fill IDs uniquely, record actual quantities and fees, and reconcile remaining cash and positions only after verifying terminal status. An ambiguous submission timeout stops further execution for that account. Never blindly retry or match by amount and time alone. Resume only after confirming the original order's identity and fills through documented order/trade reads or manual reconciliation. Provider-side idempotency keys and reliable lookup by client-generated ID remain prerequisites to verify. The existing paper ledger must remain separate.

## Migration and rollout

Revision 0004_live_readiness adds one table and one index. It stores an owner FK, unique per-owner UUID or the fixed stop key, timestamp, outcome and public rule snapshot. It stores no wallet IDs, balances, simulated quantities, estimates or credentials. Reusing a UUID returns 409 and does not re-run or insert a second audit. Checks share a per-owner wallet cooldown. Before deployment, run the revision on disposable PostgreSQL and verify lock behavior. After separate production approval, back up Neon and run `..\.venv\Scripts\python.exe -m alembic upgrade head` from the backend directory with the approved database URL. Verify revision and paper row counts, deploy backend then frontend, and check readiness with the owner session. Roll back by redeploying the previous app revision while retaining the additive audit table.
