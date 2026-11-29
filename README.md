# BTC Auto Trader

BTC/NGN automatic paper trading using public Quidax market depth, FastAPI, PostgreSQL and a React dashboard.

## Local launch

Use Python 3.11+ and Node.js 22.12+. In PowerShell, create the root `.env` from `.env.example` if needed. Set `DATABASE_URL` to your PostgreSQL URL and `TRADING_CAPITAL_NGN` to your simulated starting capital. Use the SSL parameters supplied by Neon. The initial positive capital is saved with the ledger. Later changes to the environment value do not change an existing account's capital.

```powershell
Set-Location C:\btc-auto-trader
if (!(Test-Path .env)) { Copy-Item .env.example .env }
# Edit .env before running the database initialization below.
if (!(Test-Path .venv)) { python -m venv .venv }
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
Set-Location backend
..\.venv\Scripts\python.exe -m app.db
..\.venv\Scripts\python.exe -m uvicorn app.main:app
```

Run database initialization on a new database or whenever upgrading an older schema. Leave `CRON_SECRET` blank for local polling. With a blank database URL, skip schema initialization. The market monitor and health endpoint still work and the paper engine remains inactive.

In a second PowerShell window:

```powershell
Set-Location C:\btc-auto-trader\frontend
npm ci
npm run dev
```

Open [the dashboard](http://127.0.0.1:5173). The [health endpoint](http://127.0.0.1:8000/api/health) checks API liveness. The dashboard refreshes every five seconds and shows the latest quote, paper account, positions and up to 50 recent trades.

## Paper execution

- The worker polls the public [Quidax market API](https://docs.quidax.io/reference/introduction-markets) while FastAPI runs. It samples the best bid/ask midpoint and tracks a peak, a dip of at least 2% and a rebound of at least 0.5% from the trough within a rolling 60-minute window. Each recovery permits one entry. The rolling window persists across restarts and clears on a failed market poll or a sufficiently long gap.
- Each slot has an equal budget from the starting capital, rounded down to the kobo. A buy walks executable asks, including the configured simulated fee in the budget. A sale uses bids at or above the individual position target of 2% over its volume-weighted entry. Fills require enough depth for the full order. For buys, only ask levels within the configured spread band are eligible. Sales require nonnegative realized profit after fees, and consuming one level reduces the volume available to other exits in the same poll.
- The default simulated fee is 0.25% per side. BTC quantity rounds down to satoshis, buy debits and fees round up to kobo, and sell proceeds round down to kobo. The fee is a simulation setting. Spread is already reflected in execution prices. Available cash equals starting capital plus realized net profit minus capital tied up in positions.
- The engine skips stale, invalid, crossed or excessively wide books. A PostgreSQL row lock serializes each transition with its order and trade records. A persisted book timestamp makes retries idempotent. There is no time-based liquidation or authenticated exchange request.

## Vercel Hobby pilot

1. Stop any local poller using the target Neon ledger. Confirm the target is on Neon Free and has either no starting capital set or an existing ₦100,000 paper ledger. The pilot preserves existing positions and history. It refuses to trade against a ledger funded with a different amount.
2. With the target Neon TLS connection string in the local, ignored .env, run `..\.venv\Scripts\python.exe -m app.db` from `backend`. The idempotent initializer adds the `paper_schedule` table without rewriting existing ledger tables.
3. Create two signed-in Hobby projects from this source. Select backend as the FastAPI root and frontend as the Vite root. Each already has its own vercel.json. Set backend Production environment variables `DATABASE_URL` (Neon TLS URL), `CRON_SECRET` (a random secret of at least 32 characters), `TRADING_MODE=paper`, and `FRONTEND_ORIGIN` (the exact frontend HTTPS origin). Leave database and scheduler secrets out of previews and enable Vercel's automatic system environment variables.
4. Set frontend `VITE_API_URL` to the backend HTTPS origin. Deploy both projects to Production, then check `/api/health` and the dashboard. Confirm that the `paper-trading` schedule appears and verify the first automatic quarter-hour occurrence in Schedules run history. Refresh the dashboard to check its stored quote, time and result. Check Vercel usage and Neon suspend/resume before treating this as an ongoing pilot.

The scheduled engine starts with ₦100,000 and five ₦20,000 slots. A scheduled dashboard loads once and updates on demand so an open tab does not keep Neon active. Hobby start times can vary within each 15-minute window. Missed or failed polls can hide opportunities and reset the entry sequence. Exits are checked against current depth on the next valid run. There are no historical fills. Repeated or older slots are skipped. [Schedules limits](https://vercel.com/docs/schedules/limits) · [Neon limits](https://neon.com/pricing)

## Checks

From `backend`, install `requirements-dev.txt` and run `..\.venv\Scripts\python.exe -m unittest discover -s tests`. The sequence tests use a disposable local database. From `frontend`, run `npm run build`.
