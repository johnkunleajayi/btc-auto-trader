import json
from decimal import Decimal, DecimalException
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .exact_amount import exact_scale
from .exchange import BASE_URL


class WalletError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_balances(key: str) -> dict:
    balances = {}
    for currency in ("ngn", "btc"):
        request = Request(f"{BASE_URL}/users/me/wallets/{currency}", headers={
            "Authorization": "Bearer " + key, "Accept": "application/json",
            "Cache-Control": "no-store",
            "User-Agent": "BTC-Auto-Trader/0.2",
        })
        try:
            with build_opener(NoRedirect()).open(request, timeout=4) as response:
                payload = json.loads(response.read(65536), parse_float=Decimal)
        except HTTPError as error:
            status = {401: "invalid_credentials", 403: "exchange_forbidden",
                      429: "rate_limited", 444: "rate_limited"}.get(error.code, "exchange_unavailable")
            error.close()
            raise WalletError(status) from None
        except (OSError, ValueError, HTTPException) as error:
            cause = error.reason if isinstance(error, URLError) else error
            raise WalletError("exchange_timeout" if isinstance(cause, TimeoutError)
                              else "exchange_unavailable") from None

        try:
            wallet = payload["data"]
            if wallet["currency"] != currency:
                raise ValueError
            for field, name in (("balance", "available"), ("locked", "locked")):
                raw = wallet[field]
                if type(raw) not in (str, int, Decimal):
                    raise ValueError
                amount = Decimal(raw)
                if not amount.is_finite() or not 0 <= amount < Decimal("1e18") or not exact_scale(amount, 18):
                    raise ValueError
                balances[f"{currency}_{name}"] = format(amount, "f")
        except (KeyError, TypeError, ValueError, DecimalException):
            raise WalletError("invalid_response") from None
    return balances
