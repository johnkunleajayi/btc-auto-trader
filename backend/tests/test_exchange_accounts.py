from base64 import b64encode
from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.exceptions import InvalidTag
from sqlalchemy.orm import Session

from app.exchange import OrderBook
from app.exchange_accounts import credential_cipher, minimum_slot_cost, seal, slot_budget, unseal
from app.live_rules import TradingRules
from app.models import ExchangeAccount, User
from app.quidax_wallet import WalletError, fetch_balances
import test_owner

BALANCES = {"ngn_available": "40000", "btc_available": "0.001",
            "ngn_locked": "200", "btc_locked": "0.002"}
PATH = "/api/exchange"
KEY = "mock-test-key"


class ExchangeTests(TestCase):
    setUp = test_owner.OwnerTests.setUp
    client = test_owner.OwnerTests.client
    login = test_owner.OwnerTests.login

    def test_connection_lifecycle_is_owner_scoped_and_redacts_credentials(self):
        # Keep the in-memory database alive while recreating the FastAPI app.
        keep_database = patch.object(self.engine, "dispose")
        keep_database.start()
        self.addCleanup(keep_database.stop)
        key = b64encode(b"x" * 32).decode()
        self.settings.quidax_credential_key = type(self.settings.quidax_credential_key)(key)
        cipher = credential_cipher(key)
        with Session(self.engine) as session, session.begin():
            session.add(ExchangeAccount(user_id=2, credential=seal(cipher, 2, "other-test-key"),
                                        status="verified", balances={"ngn_available": "99999"}))
        with self.client() as client:
            self.assertEqual(client.get(PATH).status_code, 401)
            self.login(client, email="trader@example.test")
            self.assertEqual(client.get(PATH).status_code, 401)
            self.login(client)
            self.assertFalse(client.get(PATH).json()["connected"])
            body = {"api_key": KEY}
            url = PATH + "/credentials"
            self.assertEqual(client.put(url, json=body).status_code, 403)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            malformed = client.put(url, json={"api_key": [KEY]}, headers=headers)
            self.assertEqual(malformed.status_code, 422)
            self.assertNotIn(KEY, malformed.text)
            with patch("app.quidax_wallet.build_opener", return_value=self.wallet_opener()):
                response = client.put(url, json=body, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["balances"], BALANCES)
                self.assertFalse(response.json()["live_trading_enabled"])
                self.assertNotIn(KEY, response.text)
                self.assertEqual(client.post(PATH + "/balances", headers=headers).status_code, 429)
            with Session(self.engine) as session:
                stored = session.get(ExchangeAccount, 1).credential
                self.assertNotIn(KEY.encode(), stored)
                self.assertEqual(unseal(cipher, 1, stored), KEY)
                with self.assertRaises(InvalidTag):
                    unseal(cipher, 2, stored)
            self.now += timedelta(seconds=20)
            with patch("app.quidax_wallet.build_opener", return_value=self.wallet_opener(401)):
                self.assertEqual(client.put(url, json={"api_key": "revoked"}, headers=headers).status_code, 422)
            self.assertEqual(client.get(PATH).json()["status"], "verified")
            self.now += timedelta(seconds=20)
            with patch("app.quidax_wallet.build_opener", return_value=self.wallet_opener()):
                self.assertEqual(client.put(url, json={"api_key": "rotated"}, headers=headers).status_code, 200)
            self.now += timedelta(seconds=20)
            book = OrderBook(int(self.now.timestamp() * 1000), ((Decimal("99000000"), Decimal(1)),),
                             ((Decimal("100000000"), Decimal(1)),))
            rules = TradingRules(8, 2, 0, Decimal("1250"), True)
            with patch("app.quidax_wallet.build_opener", return_value=self.wallet_opener()), patch(
                "app.exchange.QuidaxMarketData.order_book", return_value=book
            ), patch("app.exchange_accounts.fetch_trading_rules", return_value=rules):
                cap = PATH + "/live-capital"
                self.assertEqual(client.put(cap, json={"amount_ngn": "19999"}, headers=headers).status_code, 422)
                result = client.put(cap, json={"amount_ngn": "20000"}, headers=headers).json()
                self.assertEqual(result["position_budget_ngn"], "4000.00")
            self.now += timedelta(seconds=20)
            with patch("app.quidax_wallet.build_opener", return_value=self.wallet_opener()), patch(
                "app.exchange.QuidaxMarketData.order_book", return_value=book
            ):
                response = client.put(cap, json={"amount_ngn": "40000.01"}, headers=headers)
                self.assertEqual(response.status_code, 422)
                self.assertIn("available Quidax NGN", response.text)
            self.now += timedelta(seconds=20)
            with patch("app.quidax_wallet.build_opener", return_value=self.wallet_opener(403)):
                response = client.post(PATH + "/balances", headers=headers)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["detail"], "Exchange forbidden")
                self.assertNotIn(KEY, response.text)
            self.assertEqual(client.get(PATH).json()["status"], "exchange_forbidden")
        with self.client() as client:
            self.login(client)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            self.assertEqual(client.get(PATH).json()["live_capital_ngn"], "20000.00")
            self.assertFalse(client.delete(PATH + "/credentials", headers=headers).json()["connected"])
            self.assertEqual(client.post(PATH + "/balances", headers=headers).status_code, 409)
        with Session(self.engine) as session:
            self.assertIsNone(session.get(ExchangeAccount, 1).credential)
            self.assertEqual(session.get(ExchangeAccount, 2).balances["ngn_available"], "99999")

    @staticmethod
    def wallet_opener(status=None):
        import json
        opener = Mock()

        def open_wallet(request, timeout):
            assert request.get_method() == "GET"
            assert request.get_header("User-agent") == "BTC-Auto-Trader/0.2"
            assert request.get_header("Authorization").startswith("Bearer ")
            currency = request.full_url.rsplit("/", 1)[-1]
            assert currency in {"ngn", "btc"}
            if status:
                raise HTTPError(request.full_url, status, KEY, {}, None)
            return BytesIO(json.dumps({"data": {"currency": currency,
                           "balance": BALANCES[currency + "_available"],
                           "locked": BALANCES[currency + "_locked"]}}).encode())

        opener.open.side_effect = open_wallet
        return opener

    def test_wallet_failure_mapping_and_no_secret_in_error(self):
        for failure, expected in [(TimeoutError(KEY), "exchange_timeout"),
                                  (URLError(KEY), "exchange_unavailable")]:
            with patch("app.quidax_wallet.build_opener") as opener:
                opener.return_value.open.side_effect = failure
                with self.assertRaisesRegex(WalletError, expected) as raised:
                    fetch_balances(KEY)
                self.assertNotIn(KEY, str(raised.exception))
        with patch("app.quidax_wallet.build_opener") as opener:
            opener.return_value.open.return_value = BytesIO(b'{"data": []}')
            with self.assertRaisesRegex(WalletError, "invalid_response"):
                fetch_balances(KEY)

    def test_wallet_json_numbers_keep_exact_decimal_values(self):
        for value, expected in (("0.123456789012345678", "0.123456789012345678"), ("true", None)):
            with patch("app.quidax_wallet.build_opener") as opener:
                def respond(request, timeout):
                    currency = request.full_url.rsplit("/", 1)[-1]
                    return BytesIO(
                        f'{{"data":{{"currency":"{currency}","balance":{value},"locked":0}}}}'.encode()
                    )
                opener.return_value.open.side_effect = respond
                if expected is None:
                    with self.assertRaisesRegex(WalletError, "invalid_response"):
                        fetch_balances(KEY)
                else:
                    self.assertEqual(fetch_balances(KEY)["ngn_available"], expected)

    def test_slot_budget_and_fee_reserve(self):
        book = OrderBook(0, (), ((Decimal("300000001"), Decimal(1)),))
        self.assertEqual(slot_budget(Decimal("20000.04")), Decimal("4000.00"))
        rules = TradingRules(5, 0, 0, Decimal("1000"), True)
        self.assertEqual(minimum_slot_cost(book, rules), Decimal("3005"))

    def test_additive_migration_preserves_existing_user(self):
        migration = import_module("migrations.versions.0003_exchange_accounts")
        with self.engine.begin() as connection:
            ExchangeAccount.__table__.drop(connection)
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                migration.upgrade()
        with Session(self.engine) as session:
            self.assertEqual(session.get(User, 1).email, test_owner.OWNER_EMAIL)
            self.assertIsNone(session.get(ExchangeAccount, 1))
