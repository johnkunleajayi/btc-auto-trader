# Phase 3C live execution

Deployment defaults to disabled. The existing Vercel paper schedule remains the only scheduler. It first completes the paper cycle, then supplies its depth observation to the separate live ledger. One live order may be claimed per slot of scheduled time, and one outstanding order blocks all further live submissions. Each buy uses the existing dip/recovery parameters and one of five equal live allocations. Each sell uses the net-target percentage captured at entry and only the BTC verified in that live position. Limit orders use the best executable level, confirmed quote-denominated fee ceiling, current exchange precision and minimums, fresh wallet balances and capped available depth.

The owner can stop live submissions immediately after any in-flight request releases the account lock. Stopping leaves existing orders on Quidax and reconciliation still polls known IDs. Check or cancel resting orders in Quidax directly. No automated cancellation or withdrawal routes are included. A submitted order is never blindly retried. If no exchange ID was received, the durable intent remains blocked even when the owner stops and attempts to re-enable. There is no automatic resolution. The stopped owner can reconcile using a terminal Quidax order ID independently verified against the exact submission. The API checks account access, market, side, original quantity, price, timing, and actual fees. If no matching ID or fee evidence is available, leave the intent blocked.

When a known order is still open or partially filled, its claim retains the full reservation until a terminal status is available. Terminal fills must match the acknowledged order identity, amount, side, price limit and reported executed volume, with explicit NGN fees. Fills and cost-basis changes commit together. Recent settled sell orders expose realized profit. Changing or disconnecting credentials is blocked while live execution is enabled or exposure remains.

## Before enabling real orders

Confirm directly with Quidax that the exact connected key/account can trade BTC/NGN and has appropriate permissions, including no withdrawal authority. Verify current minimum units, volume and price precision, supported order states, exact order detail and fee payload, fee currency and maximum fee. The public market metadata has reported `is_visible: false`; public quotes and a successful authorized orders GET do not verify eligibility. The public order-done example shows fill values but does not establish a per-fill fee object. Confirm this contract with read-only evidence or a provider-supported sandbox before production activation. The app never assumes an actual fee from the public rate.

Use Live Activation Preflight as the owner while stopped. Quidax does not document a non-trading check for order-write permission, so record explicit owner attestation only after independent confirmation. Confirm the maximum NGN fee with Quidax and enter existing filled BTC/NGN buy and sell limit order IDs. The preflight reads their actual NGN fees and leaves live trading stopped. Changing credentials invalidates the attestation and fee evidence. Existing environment attestation values do not satisfy preflight.

- [Submit spot order](https://docs.quidax.io/reference/create-a-sell-or-buy-order)
- [Read order details](https://docs.quidax.io/reference/get-an-order-details)
- [Order states](https://docs.quidax.io/reference/get-all-orders)
- [Order fill example](https://docs.quidax.io/docs/order-done)

## Deployment after separate approval

1. Back up the verified production Neon branch. Provide the production migration connection securely in `DATABASE_URL` for the terminal session and confirm its hostname against the Vercel production configuration without displaying the URL.
2. From `C:\btc-auto-trader\backend`, run `..\.venv\Scripts\python.exe -m alembic current`. Expect `0004_live_readiness`. Run `..\.venv\Scripts\python.exe -m alembic upgrade 0006_live_preflight` and confirm the revision with `current` again. Revisions 0005 and 0006 add live ledger and preflight tables with no paper or credential data rewrite.
3. Release the reviewed files through the existing GitHub and Vercel projects. Check the API, dashboard and next paper schedule with live execution stopped. To roll back, redeploy the earlier app and retain live ledger tables. An earlier app build will not reconcile live orders, so if any exist the owner must manage them on Quidax before rollback.
