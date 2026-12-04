import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from hmac import compare_digest
from threading import Thread

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, StrictBool, StrictStr, Field
from typing import Literal
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from .auth import OwnerAuth, digest
from .config import PILOT_CAPITAL, POSITION_LIMIT, SCHEDULE_NAME, SCHEDULE_SECONDS, Settings
from .db import database_engine
from .exchange import BTC_NGN, QuidaxMarketData
from .exchange_accounts import exchange_router
from .live_execution import LiveTrader, live_router
from .live_readiness import readiness_router
from .monitor import PaperMonitor
from .paper import PaperLedger, PositionNotOpen, minimum_allocation


class ControlUpdate(BaseModel):
    side: Literal['buying', 'selling']
    enabled: StrictBool


class SellTargetUpdate(BaseModel):
    target_ngn: StrictStr = Field(pattern=r"^[0-9]{1,12}(?:\.[0-9]{1,2})?$")


class AllocationUpdate(BaseModel):
    authorized_capital_ngn: StrictStr = Field(pattern=r"^[0-9]{1,12}(?:\.[0-9]{1,2})?$")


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

    app = FastAPI(title="BTC Auto Trader", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    auth = OwnerAuth(settings, engine)
    app.include_router(auth.router())
    app.include_router(exchange_router(auth, engine, settings, monitor.exchange, clock))
    live_trader = LiveTrader(engine, settings, clock)
    app.include_router(live_router(auth, live_trader))
    app.include_router(readiness_router(auth, engine, settings, monitor.exchange, clock))

    @app.middleware("http")
    async def disable_caching(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post("/api/controls")
    def controls(request: Request, change: ControlUpdate):
        user_id = auth.require(request, csrf=True)
        try:
            return PaperLedger(engine, settings, clock, user_id=user_id).set_control(change.side, change.enabled)
        except PermissionError:
            raise HTTPException(403, "Owner access required") from None
        except SQLAlchemyError:
            raise HTTPException(503, "Trading settings unavailable") from None

    def change_target(request: Request, position_id: int, target: Decimal | None):
        user_id = auth.require(request, csrf=True)
        if target is not None and not 0 < target < Decimal("1000000000000"):
            raise HTTPException(422, "Enter a positive NGN target below ₦1 trillion")
        try:
            return PaperLedger(engine, settings, clock, user_id=user_id).set_position_target(position_id, target)
        except PositionNotOpen:
            raise HTTPException(409, "Only open positions can be changed") from None
        except LookupError:
            raise HTTPException(404, "Position not found") from None
        except SQLAlchemyError:
            raise HTTPException(503, "Position target unavailable") from None

    @app.put("/api/positions/{position_id}/sell-target")
    def update_target(request: Request, position_id: int, change: SellTargetUpdate):
        return change_target(request, position_id, Decimal(change.target_ngn))

    @app.delete("/api/positions/{position_id}/sell-target")
    def reset_target(request: Request, position_id: int):
        return change_target(request, position_id, None)

    @app.put("/api/capital-allocation")
    def update_allocation(request: Request, change: AllocationUpdate):
        user_id = auth.require(request, csrf=True)
        amount = Decimal(change.authorized_capital_ngn)
        minimum = minimum_allocation(settings.paper_fee_percent / 100)
        if not minimum <= amount < Decimal("1000000000000"):
            raise HTTPException(422, f"Allocation must be at least ₦{minimum:,.2f} and below ₦1 trillion")
        try:
            return PaperLedger(engine, settings, clock, user_id=user_id).set_allocation(amount)
        except PermissionError:
            raise HTTPException(403, "Owner access required") from None
        except SQLAlchemyError:
            raise HTTPException(503, "Capital allocation unavailable") from None

    @app.get("/api/health")
    def health():
        return {"status": "ok", "mode": settings.trading_mode}

    schedule_log = logging.getLogger("uvicorn.error")

    def record_schedule(slot, paper_result, live_result, book=None, observed_at=None):
        try:
            live_trader.record_schedule(slot, paper_result, live_result, book, observed_at)
        except SQLAlchemyError:
            schedule_log.warning("trading schedule diagnostic write failed slot=%s", slot)
        log = schedule_log.warning if live_result in {
            "paper_failed", "database_unavailable", "evaluation_failed", "exchange_unavailable",
            "unsuitable_quote", "strategy_unavailable", "account_unverified", "submission_uncertain",
            "reconciliation_blocked", "fee_unverified", "order_rejected",
        } else schedule_log.info
        log("trading schedule completed slot=%s paper=%s live=%s", slot, paper_result, live_result)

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
        schedule_log.info("trading schedule received slot=%s", slot)
        book = None
        observed_at = None

        def scheduled_book():
            nonlocal book, observed_at
            book = monitor.exchange.order_book(BTC_NGN)
            observed_at = clock()
            return book

        try:
            result = ledger.scheduled_tick(slot, scheduled_book)
        except SQLAlchemyError:
            result = "database_unavailable"
        except Exception:
            result = "evaluation_failed"
        live_result = None
        retry_live = False
        if result == "duplicate_or_old":
            try:
                retry_live = ledger.is_current_schedule_slot(slot) and live_trader.needs_schedule_retry(slot)
                if retry_live:
                    try:
                        scheduled_book()
                    except MarketDataError:
                        book = None
            except SQLAlchemyError:
                raise HTTPException(503, "Could not inspect the live scheduler retry checkpoint") from None
        if retry_live or result not in {"duplicate_or_old", "expired"}:
            try:
                live_result = live_trader.cycle(slot, None if result in {"database_unavailable", "evaluation_failed"} else book)
            except SQLAlchemyError:
                live_result = "database_unavailable"
            except Exception:
                live_result = "evaluation_failed"
            record_schedule(slot, result, live_result, book, observed_at)
        if result in {"database_unavailable", "evaluation_failed"}:
            raise HTTPException(503 if result == "database_unavailable" else 500,
                                {"paper": result, "live": live_result})
        if result == "market_unavailable":
            raise HTTPException(503, "Fresh Quidax depth unavailable")
        if live_result in {"database_unavailable", "evaluation_failed"}:
            raise HTTPException(503, {"paper": result, "live": live_result})
        return {"status": result, "live": live_result} if live_result not in {None, "disabled"} else {"status": result}

    @app.get("/api/status")
    def status(request: Request):
        user_id = auth.require(request)
        account_ledger = PaperLedger(engine, settings, clock, user_id=user_id)
        capital = PILOT_CAPITAL if settings.scheduled else settings.trading_capital_ngn
        worker = monitor.worker
        account = {}
        try:
            account = account_ledger.dashboard()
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
            "csrf_token": digest("csrf:" + request.cookies[auth.session_cookie]),
            "controls": {"buying": False, "selling": False},
            "lookback_minutes": settings.lookback_minutes,
            "fee_percent": str(settings.paper_fee_percent),
            "quote": monitor.market_status(),
            **account,
        }

    return app


app = create_app()
