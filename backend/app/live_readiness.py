"""Owner-only readiness checks. No exchange mutation or scheduler entry point."""
from datetime import UTC, timedelta
from decimal import Decimal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .exchange import BTC_NGN, MarketDataError
from .exchange_accounts import credential_cipher, field, slot_budget, unseal
from .live_models import LiveAccount
from .live_rules import MIN_CAPITAL, fetch_trading_rules, validate_buy
from .models import ExchangeAccount, LiveReadinessEvent, User
from .quidax_wallet import WalletError, fetch_balances

STOP = "stop"


def as_utc(timestamp):
    return timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)


def readiness_router(auth, engine, settings, market, clock):
    router = APIRouter(prefix="/api/exchange/readiness")

    def latest(session, user_id):
        return session.scalar(select(LiveReadinessEvent).where(
            LiveReadinessEvent.user_id == user_id, LiveReadinessEvent.event_key.not_like("lr-%"), LiveReadinessEvent.event_key.not_in((STOP, "live-order-error", "live-schedule-check", "live-order-recovery", "live-market-sync", "live-incident-20261204-0213", "slot1-admin-close-20261204", "slot1-activation-override")),
        ).order_by(LiveReadinessEvent.created_at.desc(), LiveReadinessEvent.event_key).limit(1))

    def display(event, stop):
        return {
            "emergency_stopped": True,
            "stop_recorded_at": as_utc(stop.created_at).isoformat() if stop else None,
            "live_trading_enabled": False,
            "order_eligibility_verified": False,
            "last_dry_run": {
                "checked_at": as_utc(event.created_at).isoformat(), "outcome": event.outcome, "rules": event.rules,
            } if event else None,
        }

    def execute(user_id, action, event_key=None, quantity=None):
        try:
            with Session(engine) as session, session.begin():
                if action != "status":
                    session.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
                stop = session.get(LiveReadinessEvent, (user_id, STOP))
                previous = latest(session, user_id)
                if action == "status":
                    return display(previous, stop)
                now = clock()
                if action == STOP:
                    live = session.get(LiveAccount, user_id)
                    if live is not None:
                        live.enabled = False
                        live.stopped = True
                        live.samples = []
                    if stop is None:
                        stop = LiveReadinessEvent(user_id=user_id, event_key=STOP, created_at=now, outcome="stopped")
                        session.add(stop)
                    return display(previous, stop)
                if session.get(LiveReadinessEvent, (user_id, event_key)):
                    raise HTTPException(409, "Dry-run request already processed. Check the latest readiness result before retrying.")
                if previous and now < as_utc(previous.created_at) + timedelta(seconds=20):
                    raise HTTPException(429, "Wait before requesting another dry-run")

                account = session.get(ExchangeAccount, user_id)
                rules = estimate = None
                try:
                    rules = fetch_trading_rules()
                except MarketDataError:
                    outcome = "rules_unavailable"
                else:
                    outcome, estimate = simulate(account, rules, quantity)
                event = LiveReadinessEvent(user_id=user_id, event_key=event_key, created_at=clock(),
                                           outcome=outcome or "simulation_passed",
                                           rules=rules.display() if rules else None)
                session.add(event)
                return {**display(event, stop), "simulation_only": True, "estimate": estimate}
        except SQLAlchemyError:
            raise HTTPException(503, "Live readiness data unavailable") from None

    def simulate(account, rules, quantity):
        if account is None or not account.credential:
            return "exchange_not_connected", None
        if account.live_capital_ngn is None or account.live_capital_ngn < MIN_CAPITAL:
            return "capital_not_authorized", None
        now = clock()
        if account.next_request_at and now < as_utc(account.next_request_at):
            return "wallet_check_cooldown", None
        account.next_request_at = now + timedelta(seconds=20)
        try:
            cipher = credential_cipher(settings.quidax_credential_key.get_secret_value())
            balances = fetch_balances(unseal(cipher, account.user_id, account.credential))
        except (WalletError, InvalidTag, HTTPException):
            return "wallet_unverified", None
        try:
            book = market.order_book(BTC_NGN)
        except MarketDataError:
            return "market_data_unavailable", None
        capital = account.live_capital_ngn
        return validate_buy(rules, book, quantity, capital, slot_budget(capital),
                            Decimal(balances["ngn_available"]), clock(), settings)

    @router.get("")
    def status(request: Request):
        return execute(auth.require(request), "status")

    @router.post("/stop")
    def stop(request: Request):
        return execute(auth.require(request, csrf=True), STOP)

    @router.post("/dry-run")
    async def dry_run(request: Request):
        user_id = await run_in_threadpool(auth.require, request, csrf=True)
        try:
            identifier = UUID(request.headers.get("idempotency-key", ""))
            if identifier.version != 4:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "A UUIDv4 Idempotency-Key is required") from None
        quantity = Decimal(await field(request, "quantity_btc", r"[0-9]{1,8}(?:\.[0-9]{1,18})?"))
        return await run_in_threadpool(execute, user_id, "simulate", str(identifier), quantity)

    return router
