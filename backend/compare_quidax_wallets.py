"""Compare fixed-origin Quidax wallet GETs without printing or reading bodies."""

import re
import warnings
from getpass import GetPassWarning, getpass
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

import requests

from app.quidax_wallet import BASE_URL, NoRedirect


def report(profile, currency, status):
    category = {401: "unauthorized", 403: "forbidden", 404: "not_found",
                429: "rate_limited", 444: "rate_limited"}.get(status)
    if category is None:
        category = "success" if 200 <= status < 300 else "other_http_status"
    print(f"{profile} {currency.upper()} {status} {category}")


def main():
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            key = getpass("Quidax Exchange API key: ")
        except (GetPassWarning, EOFError, KeyboardInterrupt):
            raise SystemExit("An interactive terminal with hidden input is required.") from None
    if not re.fullmatch(r"[\x21-\x7e]{1,512}", key):
        raise SystemExit("Invalid key input format.")

    common = {"Accept": "application/json", "Authorization": f"Bearer {key}"}
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with requests.Session() as session:
        session.trust_env = False
        for currency in ("ngn", "btc"):
            url = f"{BASE_URL}/users/me/wallets/{currency}"
            for profile, agent in (("urllib-default", None), ("urllib-app", "BTC-Auto-Trader/0.2")):
                headers = {**common, "Cache-Control": "no-store"}
                if agent:
                    headers["User-Agent"] = agent
                try:
                    with opener.open(Request(url, headers=headers), timeout=4) as response:
                        report(profile, currency, response.status)
                except HTTPError as error:
                    report(profile, currency, error.code)
                    error.close()
                except (URLError, TimeoutError, HTTPException):
                    print(f"{profile} {currency.upper()} - network_error")
            try:
                with session.get(url, headers={**common, "Content-Type": "application/json"},
                                 timeout=10, allow_redirects=False, stream=True) as response:
                    report("requests-tradeflow", currency, response.status_code)
            except requests.RequestException:
                print(f"requests-tradeflow {currency.upper()} - network_error")


if __name__ == "__main__":
    main()
