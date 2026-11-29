from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hmac import compare_digest
from threading import Thread

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from .config import PILOT_CAPITAL, POSITION_LIMIT, SCHEDULE_NAME, SCHEDULE_SECONDS, TARGET_PERCENT, Settings
from .db import database_engine
from .exchange import BTC_NGN, QuidaxMarketData
from .monitor import PaperMonitor
from .paper import PaperLedger


def create_app(settings: Settings | None = None, *, exchange=None, clock=lambda: datetime.now(UTC)) -> FastAPI:
    settings = settings if settings is not None else Settings()
    url = settings.database_url.get_secret_value()
    engine = database_engine(url, scheduled=settings.scheduled) if url else None
    ledger = PaperLedger(engine, settings, clock) if engine is not None else None
    monitor = PaperMonitor(settings, exchange if exchange is not None else QuidaxMarketData(), ledger)

    @asynccontextmanager
    async def lifespan(_app):
        thread = None
        if not settings.scheduled:
            monitor.stop.clear()
            thread = Thread(target=monitor.run, name="paper-market-monitor", daemon=True)
            thread.start()
        try:
            yield
        finally:
            if thread is not None:
                monitor.stop.set()
                await run_in_threadpool(thread.join, 25)
            if engine is not None:
                engine.dispose()

    app = FastAPI(title="BTC Auto Trader", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list({settings.frontend_origin, "http://127.0.0.1:5173"}),
        allow_methods=["GET"],
    )

    @app.get("/api/health")
    def health():
        return {"status": "ok", "mode": settings.trading_mode}

    @app.post("/api/paper/tick", include_in_schema=False)
    def scheduled_tick(request: Request):
        secret = settings.cron_secret.get_secret_value()
        authorization = request.headers.get("authorization", "")
        if not settings.schedule_enabled or not secret or not compare_digest(
            authorization.encode(), f"Bearer {secret}".encode(),
        ):
            raise HTTPException(401, "Unauthorized")
        if request.headers.get("ce-vssschedulename") != SCHEDULE_NAME:
            raise HTTPException(400, "Invalid schedule name")
        try:
            scheduled_at = datetime.fromisoformat(request.headers["ce-vssscheduledat"])
            if scheduled_at.tzinfo is None or scheduled_at.microsecond:
                raise ValueError
            slot = int(scheduled_at.timestamp())
            if slot % SCHEDULE_SECONDS:
                raise ValueError
        except (KeyError, ValueError, OverflowError):
            raise HTTPException(400, "Invalid scheduled time") from None
        if not 0 <= clock().timestamp() - slot < 2 * SCHEDULE_SECONDS:
            return {"status": "expired"}
        if ledger is None:
            raise HTTPException(503, "Paper database unavailable")
        try:
            result = ledger.scheduled_tick(slot, lambda: monitor.exchange.order_book(BTC_NGN))
        except SQLAlchemyError:
            raise HTTPException(503, "Paper database unavailable") from None
        if result == "capital_mismatch":
            raise HTTPException(409, "Existing paper ledger capital differs from the pilot capital")
        if result == "market_unavailable":
            raise HTTPException(503, "Fresh Quidax depth unavailable")
        return {"status": result}

    @app.get("/api/status")
    def status(response: Response):
        response.headers["Cache-Control"] = "no-store"
        capital = PILOT_CAPITAL if settings.scheduled else settings.trading_capital_ngn
        worker = monitor.worker
        account = {}
        if ledger:
            try:
                account = ledger.dashboard()
            except SQLAlchemyError:
                worker = "database_unavailable"
        return {
            "mode": settings.trading_mode,
            "scheduled": settings.scheduled,
            "engine": worker,
            "market": f"{BTC_NGN.base}/{BTC_NGN.quote}",
            "exchange": "Quidax",
            "position_limit": POSITION_LIMIT,
            "capital_ngn": format(capital, ".2f"),
            "position_budget_ngn": format(capital / POSITION_LIMIT, ".2f") if settings.scheduled else format(settings.position_budget_ngn, ".2f"),
            "dip_percent": str(settings.dip_percent),
            "recovery_percent": str(settings.recovery_percent),
            "lookback_minutes": settings.lookback_minutes,
            "target_percent": str(TARGET_PERCENT),
            "fee_percent": str(settings.paper_fee_percent),
            "quote": monitor.market_status(),
            **account,
        }

    return app


app = create_app()
