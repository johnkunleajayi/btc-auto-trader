import base64
import json
import re
from datetime import UTC, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, localcontext
from os import urandom

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .config import POSITION_LIMIT
from .exchange import BTC_NGN, MarketDataError
from .live_models import LiveAccount, LiveOrder, LivePosition, current_cycle
from .live_rules import MIN_CAPITAL, fetch_trading_rules
from .models import ExchangeAccount, User
from .quidax_wallet import WalletError, fetch_balances

def credential_cipher(key):
    try:
        raw = base64.b64decode(key, validate=True)
        if len(raw) != 32:
            raise ValueError
        return AESGCM(raw)
    except ValueError:
        raise HTTPException(503, "Exchange credential encryption is unavailable") from None


def seal(cipher, user_id, key):
    nonce = urandom(12)
    return nonce + cipher.encrypt(nonce, key.encode("ascii"), f"quidax:{user_id}".encode())


def unseal(cipher, user_id, sealed):
    return cipher.decrypt(sealed[:12], sealed[12:], f"quidax:{user_id}".encode()).decode("ascii")


def slot_budget(amount):
    return (amount / POSITION_LIMIT).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def minimum_slot_cost(book, rules):
    best_ask = book.asks[0][0]
    step = Decimal(1).scaleb(-rules.base_precision)
    tick = Decimal(1).scaleb(-rules.price_precision)
    quantity = (rules.minimum_order_ngn / best_ask).quantize(step, rounding=ROUND_CEILING)
    remaining = quantity
    for price, depth in book.asks:
        fill = min(remaining, depth)
        remaining -= fill
        if not remaining:
            quote_step = Decimal(1).scaleb(-rules.quote_precision)
            ceiling = (quantity * price.quantize(tick, rounding=ROUND_CEILING)).quantize(quote_step, rounding=ROUND_CEILING)
            return ceiling + rules.fee_reserve(ceiling)
    raise HTTPException(422, "Insufficient market depth to validate the allocation")


def snapshot(account):
    amount = account.live_capital_ngn if account else None
    synchronized = account.synced_at if account else None
    return {
        "connected": bool(account and account.credential),
        "status": account.status if account and account.credential else "disconnected",
        "balances": account.balances if account else None,
        "last_synced_at": synchronized.replace(tzinfo=UTC).isoformat() if synchronized else None,
        "live_capital_ngn": str(amount) if amount is not None else None,
        "position_budget_ngn": str(slot_budget(amount)) if amount is not None else None,
        "position_count": POSITION_LIMIT,
        "live_trading_enabled": False,
        "withdrawal_permission": "unverified",
    }


async def fields(request, *, optional=(), **patterns):
    # Parse here so request validation responses never echo a supplied secret.
    try:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise ValueError
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                raise ValueError
            body.extend(chunk)
        supplied = json.loads(body)
        if not isinstance(supplied, dict):
            raise ValueError
        values = []
        for name, pattern in patterns.items():
            if name in optional and name not in supplied:
                values.append(None)
                continue
            value = supplied[name]
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError
            values.append(value)
        return tuple(values)
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "Invalid exchange settings input") from None


async def field(request, name, pattern):
    value, = await fields(request, **{name: pattern})
    return value


def exchange_router(auth, engine, settings, market, clock, wallet_reader=fetch_balances):
    from starlette.concurrency import run_in_threadpool

    router = APIRouter(prefix="/api/exchange")

    def execute(user_id, action, value=None):
        failure = None
        try:
            with Session(engine) as session, session.begin():
                if action != "read":
                    session.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
                account = session.get(ExchangeAccount, user_id)
                if action == "read":
                    return snapshot(account)
                if account is None:
                    account = ExchangeAccount(user_id=user_id)
                    session.add(account)
                if action in {"connect", "disconnect"}:
                    live = session.get(LiveAccount, user_id)
                    if live is not None and (live.enabled or session.scalar(
                        select(LivePosition.slot).where(LivePosition.user_id == user_id).limit(1)
                    ) is not None or session.scalar(select(LiveOrder.id).where(
                        LiveOrder.user_id == user_id, current_cycle(user_id), LiveOrder.state.in_(("claimed", "submitted", "unknown")),
                    ).limit(1)) is not None):
                        raise HTTPException(409, "Live trading must be disabled and live exposure reconciled before changing credentials")
                if action == "disconnect":
                    account.credential = account.balances = account.synced_at = account.live_capital_ngn = None
                    account.status = "disconnected"
                    return snapshot(account)
                if action != "connect" and not account.credential:
                    raise HTTPException(409, "Connect Quidax first")
                cipher = credential_cipher(settings.quidax_credential_key.get_secret_value())
                now = clock()
                if account.next_request_at and now < account.next_request_at.replace(tzinfo=UTC):
                    raise HTTPException(429, "Wait before requesting another Quidax check")
                account.next_request_at = now + timedelta(seconds=20)
                try:
                    key = value if action == "connect" else unseal(cipher, user_id, account.credential)
                    balances = wallet_reader(key)
                    if action == "connect":
                        account.credential = seal(cipher, user_id, key)
                        account.live_capital_ngn = None
                    account.balances, account.synced_at, account.status = balances, clock(), "verified"
                    if action == "capital":
                        if value > Decimal(balances["ngn_available"]):
                            raise HTTPException(422, "Allocation exceeds available Quidax NGN")
                        rules = fetch_trading_rules()
                        book = market.order_book(BTC_NGN)
                        if not book.fresh(clock(), settings.max_quote_age_seconds):
                            raise MarketDataError()
                        with localcontext() as context:
                            context.prec = 64
                            minimum = minimum_slot_cost(book, rules)
                        if slot_budget(value) < minimum:
                            raise HTTPException(422, "Per-position budget cannot cover the minimum BTC/NGN order and fee reserve")
                        account.live_capital_ngn = value
                except WalletError as error:
                    code = str(error)
                    if code not in {"invalid_credentials", "exchange_forbidden", "rate_limited",
                                    "exchange_timeout", "exchange_unavailable", "invalid_response"}:
                        code = "exchange_unavailable"
                    if action != "connect":
                        account.status = code
                    failure = HTTPException(429 if code == "rate_limited" else
                                            422 if code in {"invalid_credentials", "exchange_forbidden"} else 502,
                                            code.replace("_", " ").capitalize())
                except (InvalidTag, MarketDataError):
                    failure = HTTPException(503, "Could not verify exchange settings")
                except HTTPException as error:
                    failure = error
                response = snapshot(account)
        except SQLAlchemyError:
            raise HTTPException(503, "Exchange settings unavailable") from None
        if failure:
            raise failure
        return response

    @router.get("")
    def status(request: Request):
        return execute(auth.require(request), "read")

    @router.put("/credentials")
    async def connect(request: Request):
        user = await run_in_threadpool(auth.require, request, csrf=True)
        key = await field(request, "api_key", r"[\x21-\x7e]{1,512}")
        return await run_in_threadpool(execute, user, "connect", key)

    @router.post("/balances")
    def synchronize(request: Request):
        return execute(auth.require(request, csrf=True), "sync")

    @router.delete("/credentials")
    def disconnect(request: Request):
        return execute(auth.require(request, csrf=True), "disconnect")

    @router.put("/live-capital")
    async def capital(request: Request):
        user = await run_in_threadpool(auth.require, request, csrf=True)
        amount = Decimal(await field(request, "amount_ngn", r"[0-9]{1,12}(?:\.[0-9]{1,2})?"))
        if amount < MIN_CAPITAL:
            raise HTTPException(422, "Minimum authorized capital is ₦20,000")
        return await run_in_threadpool(execute, user, "capital", amount)

    return router
