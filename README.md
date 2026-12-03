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

Open [the dashboard](http://127.0.0.1:5173). The [health endpoint](http://127.0.0.1:8000/api/health) checks API liveness. After sign-in, the local dashboard refreshes every five seconds and shows the latest quote, paper account, positions and up to 50 recent trades.

## Paper execution and owner access

The owner signs in with Google. Buying and selling controls are independent and start stopped. Schedules keep checking Quidax while signed out and while both sides are stopped. The 15-minute cadence can miss setups and exits between observations.

The owner's five slots each reserve up to ₦20,000, including entry fees. The engine uses a 0.6% pullback and 0.2% recovery in the persisted recent midpoint observations, with a 60-minute lookback by default. It skips high round-trip execution costs and uses fresh ask and bid depth for fills. New positions target 0.35% net profit after rounded fees, and existing positions retain their stored price targets and avoid loss-making exits. The thresholds are stored in the owner's trading_settings row, and the ledger records decisions for each check.

## Production configuration

- In Google Auth Platform, configure an External audience and add johnkunleajayi@gmail.com as the test user if the app is in Testing. Create a Web application OAuth client with redirect URI https://btc-auto-trader.vercel.app/api/auth/google/callback.
- In the backend Vercel project's Production environment set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and a random SESSION_SECRET of at least 32 characters. Keep the existing DATABASE_URL and CRON_SECRET. FRONTEND_ORIGIN must be https://btc-auto-trader.vercel.app. Frontend API requests now use the same-origin Vercel rewrite.
- Run the schema initializer against the target PostgreSQL database before deploying. It preserves the original balances, positions, orders, fills and trades and assigns them to the owner. Verify /api/status returns 401 before sign-in, then sign in and check both controls and the latest scheduled run.
- Keep old backend deployment URLs protected so the pre-authentication status endpoint cannot be reached through an old deployment.

## Checks

From `backend`, install `requirements-dev.txt` and run `..\.venv\Scripts\python.exe -m unittest discover -s tests`. The sequence tests use a disposable local database. From `frontend`, run `npm run build`.

## Deploy custom automatic sell targets

1. Rehearse on a disposable database with the current schema. Confirm the intended Neon connection in the ignored root .env or DATABASE_URL environment variable. Keep credentials out of command arguments and source control.
2. From C:\btc-auto-trader\backend, install requirements-dev.txt with the project Python, then run Alembic against the intended Neon database before publishing the updated backend:

    ..\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    ..\.venv\Scripts\python.exe -m alembic upgrade head
    ..\.venv\Scripts\python.exe -m alembic current

3. Confirm current reports 0001_custom_sell_target. Deploy the backend first, then the frontend. Keep the existing Google, Neon and Vercel Schedules configuration. Verify anonymous requests are rejected and use the owner dashboard to check the original, custom and effective targets.
4. Before rolling back to a backend that does not honor custom targets, stop automatic selling. Keep the additive column and its saved settings intact during code rollback.

Target changes and paper fills use the same per-user database lock. A committed update applies to the next evaluation that obtains the lock. If a sale commits first, the target editor receives a conflict. Saving or resetting only updates the target. The scheduled engine still checks bid depth, fees and the global selling switch.

## Deploy Phase 2 capital allocation

The authorized cap is distinct from the paper ledger. A higher cap grants permission for future buys and does not fund the account. Future slot budgets are one fifth of the cap rounded down to the kobo. Each purchase also requires sufficient paper cash and room for its full fee-inclusive commitment. A lower cap leaves open positions and their budgets intact.

After approval, rehearse on a separate database with the current schema. Confirm the intended Neon URL without exposing it, then run the following from backend with the project's Python environment:

    ..\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
    ..\.venv\Scripts\python.exe -m alembic current
    ..\.venv\Scripts\python.exe -m alembic upgrade head
    ..\.venv\Scripts\python.exe -m alembic current

Expect 0002_authorized_capital at head. Deploy the backend before the frontend, then verify the owner dashboard, saved allocation, and the next scheduled PAPER run. Keep the additive column on rollback. Stop buying first if rolling back to a release that does not enforce the saved cap.
