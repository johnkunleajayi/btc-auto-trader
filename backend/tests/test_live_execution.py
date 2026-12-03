from base64 import b64encode
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.exchange import OrderBook
from app.exchange_accounts import credential_cipher, seal
from app.live_execution import LiveTrader, plan_order
from app.live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition, LivePreflight
from app.live_rules import TradingRules
from app.models import ExchangeAccount, TradingSettings, User
from app.quidax_orders import Fill, QuidaxOrders, UncertainOrder
import test_owner

D = Decimal
RULES = TradingRules(8, 2, 0, D("1250"), False)
KEY = "fictional-key"
BALANCES = {"ngn_available": "20000", "btc_available": "1"}
ROOT = "/api/exchange/live"


def book(now, midpoint=100000000):
    return OrderBook(int(now.timestamp() * 1000),
                     ((D(midpoint - 100), D(1)),), ((D(midpoint + 100), D(1)),))


class TradingTests(TestCase):
    setUp = test_owner.OwnerTests.setUp
    client = test_owner.OwnerTests.client
    login = test_owner.OwnerTests.login

    def configure(self, enabled):
        self.now = datetime(2026, 12, 3, 12, tzinfo=UTC)
        key = b64encode(b"a" * 32).decode()
        secret = type(self.settings.quidax_credential_key)
        self.settings.quidax_credential_key = secret(key)
        with Session(self.engine) as session, session.begin():
            session.get(User, 1).google_sub = "owner-sub"
            encrypted = seal(credential_cipher(key), 1, KEY)
            session.add(ExchangeAccount(user_id=1, credential=encrypted, status="verified", live_capital_ngn=D(20000)))
            session.add(LivePreflight(user_id=1, credential_digest=sha256(encrypted).hexdigest(),
                                     permission_attested_at=self.now, fee_percent=D("0.1"), fee_verified_at=self.now,
                                     buy_evidence_id="buy-evidence", sell_evidence_id="sell-evidence"))
            session.add(TradingSettings(user_id=1))
            if enabled:
                session.add(LiveAccount(user_id=1, enabled=True, stopped=False))

    def test_activation_and_stop_require_owner_csrf_and_confirmation(self):
        self.configure(False)
        with self.client() as client:
            self.assertEqual(client.get(ROOT).status_code, 401)
            self.login(client, email="trader@example.test")
            self.assertEqual(client.post(ROOT + "/activate").status_code, 401)
            self.login(client)
            self.assertTrue(client.get(ROOT).json()["stopped"])
            self.assertEqual(client.post(ROOT + "/activate").status_code, 403)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            self.assertEqual(client.post(ROOT + "/activate", json={"confirmation": "yes"}, headers=headers).status_code, 422)
            confirmation = {"confirmation": "ENABLE REAL MONEY TRADING"}
            with patch("app.live_execution.LiveTrader.verified_fee", return_value=None):
                self.assertEqual(client.post(ROOT + "/activate", json=confirmation, headers=headers).status_code, 409)
            with patch("app.quidax_orders.QuidaxOrders.verify_order_read", side_effect=UncertainOrder):
                self.assertEqual(client.post(ROOT + "/activate", json=confirmation, headers=headers).status_code, 409)
            with patch("app.quidax_orders.QuidaxOrders.verify_order_read"):
                response = client.post(ROOT + "/activate", json=confirmation, headers=headers)
            self.assertEqual(response.json(), {"enabled": True, "stopped": False})
            self.assertEqual(client.post(ROOT + "/stop").status_code, 403)
            self.assertTrue(client.post(ROOT + "/stop", headers=headers).json()["stopped"])

    def test_activation_reports_distinct_blockers_and_read_permission_error(self):
        self.configure(False)
        with self.client() as client:
            self.login(client)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            self.assertEqual(client.get(ROOT).json()["mode"], "disabled")
            self.assertEqual(client.get(ROOT).json()["authorized_capital_ngn"], "20000.00")
            self.assertEqual(client.get(ROOT).json()["slot_budget_ngn"], "4000.00")
            with Session(self.engine) as session, session.begin():
                session.get(LivePreflight, 1).permission_attested_at = None
            self.assertIn("Attest", " ".join(client.get(ROOT).json()["activation_blockers"]))
            with Session(self.engine) as session, session.begin():
                session.get(LivePreflight, 1).permission_attested_at = self.now
            with patch("app.quidax_orders.QuidaxOrders.verify_order_read",
                       side_effect=UncertainOrder(category="forbidden")):
                response = client.post(ROOT + "/activate", headers=headers,
                                       json={"confirmation": "ENABLE REAL MONEY TRADING"})
            self.assertEqual(response.status_code, 409)
            self.assertIn("403", response.json()["detail"])

    def test_preflight_is_owner_only_read_only_and_bound_to_credential(self):
        self.configure(False)
        with Session(self.engine) as session, session.begin():
            session.delete(session.get(LivePreflight, 1))
        permission = ROOT + "/preflight/permission"
        fees = ROOT + "/preflight/fees"
        attestation = {"confirmation": "I CONFIRMED BTC/NGN ORDER PERMISSION"}
        evidence = {"confirmation": "I CONFIRMED THE MAXIMUM NGN SPOT FEE",
                    "fee_percent": "0.1", "buy_order_id": "old-buy", "sell_order_id": "old-sell"}
        with self.client() as client:
            self.assertEqual(client.post(permission, json=attestation).status_code, 401)
            self.login(client)
            self.assertEqual(client.put(fees, json=evidence).status_code, 403)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            self.assertEqual(client.post(permission, json=attestation, headers=headers).status_code, 200)
            status = client.get(ROOT).json()
            self.assertTrue(status["permission_attested"])
            self.assertIsNone(status["verified_max_fee_percent"])
            self.assertEqual(status["mode"], "disabled")
            with patch("app.live_execution.fetch_trading_rules", return_value=RULES), patch(
                "app.quidax_orders.QuidaxOrders.historic_fills",
                return_value=[Fill("fill-id", D(".00002"), D("2000"), D("2"))]
            ) as history, patch("app.quidax_orders.QuidaxOrders.submit") as submit:
                self.assertEqual(client.put(fees, json={**evidence, "fee_percent": "0.01"}, headers=headers).status_code, 422)
                self.assertEqual(client.put(fees, json=evidence, headers=headers).status_code, 200)
                self.assertEqual([call.args[2] for call in history.call_args_list[-2:]], ["buy", "sell"])
                submit.assert_not_called()
            status = client.get(ROOT).json()
            self.assertEqual(status["verified_max_fee_percent"], "0.1")
            self.assertEqual(status["activation_blockers"], [])
            self.assertEqual(status["mode"], "disabled")
            with Session(self.engine) as session, session.begin():
                account = session.get(ExchangeAccount, 1)
                key = self.settings.quidax_credential_key.get_secret_value()
                account.credential = seal(credential_cipher(key), 1, KEY)
            status = client.get(ROOT).json()
            self.assertFalse(status["permission_attested"])
            self.assertIsNone(status["verified_max_fee_percent"])

    def test_recovery_requires_csrf_and_verified_terminal_response(self):
        self.configure(True)
        claim = str(uuid4())
        with Session(self.engine) as session, session.begin():
            state = session.get(LiveAccount, 1)
            state.stopped = True
            session.add(LiveOrder(id=claim, user_id=1, slot=1, side="buy", state="unknown",
                                  schedule_slot=int(self.now.timestamp()), quantity=D(".00002"),
                                  limit_price=D("100000000"), reserve=D("2002"), net_target_percent=D(".35"),
                                  fee_rate=D(".001"), created_at=self.now))
        with self.client() as client:
            self.login(client)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            payload = {"claim_id": claim, "exchange_id": "verified-id",
                       "confirmation": "I VERIFIED THIS EXACT ORDER IN QUIDAX"}
            self.assertEqual(client.post(ROOT + "/recover", json=payload).status_code, 403)
            with patch("app.quidax_orders.QuidaxOrders.terminal_fills", return_value=None):
                self.assertEqual(client.post(ROOT + "/recover", json=payload, headers=headers).status_code, 409)
            with Session(self.engine) as session:
                self.assertIsNone(session.get(LiveOrder, claim).exchange_id)
            fills = [Fill("actual-fill", D(".00002"), D("2000"), D("2.01"))]
            with patch("app.quidax_orders.QuidaxOrders.terminal_fills", return_value=fills) as read, patch(
                "app.quidax_orders.QuidaxOrders.submit"
            ) as submit:
                self.assertEqual(client.post(ROOT + "/recover", json=payload, headers=headers).status_code, 200)
                self.assertEqual(client.post(ROOT + "/recover", json=payload, headers=headers).status_code, 409)
                self.assertEqual(read.call_args.kwargs["recovery_at"], self.now)
                submit.assert_not_called()
            self.assertEqual(client.get(ROOT).json()["mode"], "stopped")
            with Session(self.engine) as session:
                self.assertEqual(session.get(LiveOrder, claim).state, "settled")
                self.assertEqual(session.get(LivePosition, (1, 1)).cost.quantize(D(".01")), D("2002.01"))

    def test_authenticated_schedule_delivers_book_to_live_engine_once(self):
        self.configure(False)
        self.settings.cron_secret = type(self.settings.cron_secret)("test-schedule")
        with self.client() as client, patch("app.exchange.QuidaxMarketData.order_book", return_value=book(self.now)), patch(
            "app.live_execution.LiveTrader.cycle", return_value="submitted"
        ) as cycle:
            headers = {"Authorization": "Bearer test-schedule", "ce-vssschedulename": "paper-trading",
                       "ce-vssscheduledat": self.now.isoformat()}
            self.assertEqual(client.post("/api/paper/tick", headers=headers).json()["live"], "submitted")
            self.assertEqual(client.post("/api/paper/tick", headers=headers).json()["status"], "duplicate_or_old")
            cycle.assert_called_once_with(int(self.now.timestamp()), book(self.now))

    def test_scheduler_claim_fills_exit_and_ambiguous_submission(self):
        self.configure(True)
        orders = Mock()
        orders.submit.return_value = "exchange-1"
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)

        def tick(midpoint):
            return trader.cycle(int(self.now.timestamp()), book(self.now, midpoint))

        def next_tick(midpoint):
            self.now += timedelta(minutes=15)
            return tick(midpoint)

        with patch("app.live_execution.fetch_trading_rules", return_value=RULES), patch(
            "app.live_execution.fetch_balances", return_value=BALANCES
        ):
            self.assertEqual(tick(100000000), "no_signal")
            self.assertEqual(next_tick(99300000), "no_signal")
            self.assertEqual(next_tick(99600000), "submitted")
            with Session(self.engine) as session:
                buy = session.scalar(select(LiveOrder))
                self.assertLessEqual(buy.reserve, D(4000))
                self.assertIsNone(session.get(LivePosition, (1, 1)))
                bought = buy.quantity
                gross = bought * buy.limit_price
            orders.terminal_fills.return_value = None
            self.assertEqual(tick(99600000), "open_at_exchange")
            orders.submit.assert_called_once()
            # A terminal partially-filled buy opens only the verified amount.
            quantity = (bought / 2).quantize(D("0.00000001"))
            gross = (gross * quantity / bought).quantize(D("0.00000001"))
            orders.terminal_fills.return_value = [Fill("buy-fill", quantity, gross, D("1.00"))]
            trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
            self.assertEqual(next_tick(100000000), "reconciled")
            with Session(self.engine) as session, session.begin():
                self.assertEqual(session.get(LivePosition, (1, 1)).quantity, quantity)
                session.get(LiveAccount, 1).stopped = True
            self.assertEqual(next_tick(102000000), "disabled")
            with Session(self.engine) as session, session.begin():
                session.get(LiveAccount, 1).stopped = False
            orders.submit.side_effect = UncertainOrder()
            self.assertEqual(next_tick(102000000), "submission_uncertain")
            self.assertEqual(next_tick(102000000), "reconciliation_blocked")
            self.assertEqual(orders.submit.call_count, 2)
            with Session(self.engine) as session:
                self.assertTrue(session.get(LiveAccount, 1).stopped)
                self.assertEqual(len(session.scalars(select(LiveExecution)).all()), 1)

    def test_terminal_sell_records_actual_fees_and_realized_trade(self):
        self.configure(True)
        quantity = D("0.00002")
        with Session(self.engine) as session, session.begin():
            session.add(LivePosition(user_id=1, slot=4, quantity=quantity, cost=D("2000"),
                                     net_target_percent=D("0.35")))
        orders = Mock()
        orders.submit.return_value = "sell-exchange"
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
        with patch("app.live_execution.fetch_trading_rules", return_value=RULES), patch(
            "app.live_execution.fetch_balances", return_value=BALANCES
        ):
            old_book = book(self.now - timedelta(minutes=1), 102000000)
            self.assertEqual(trader.cycle(int(self.now.timestamp()), old_book), "unsuitable_quote")
            orders.submit.assert_not_called()
            self.now += timedelta(minutes=15)
            self.assertEqual(trader.cycle(int(self.now.timestamp()), book(self.now, 102000000)), "submitted")
            orders.terminal_fills.return_value = [Fill("sell-fill", quantity, D("2040"), D("2.04"))]
            self.now += timedelta(minutes=15)
            self.assertEqual(trader.cycle(int(self.now.timestamp()), None), "reconciled")
        with Session(self.engine) as session:
            self.assertIsNone(session.get(LivePosition, (1, 4)))
            order = session.scalar(select(LiveOrder))
            # SQLite round-trips Numeric values through binary floats.
            self.assertEqual(order.realized_profit.quantize(D("0.01")), D("37.96"))
            self.assertEqual(session.get(LiveExecution, (order.id, "sell-fill")).fee.quantize(D("0.01")), D("2.04"))

    def test_capital_limit_and_net_profitable_sell_plan(self):
        strategy = SimpleNamespace(net_target_percent=D("0.35"))
        position = SimpleNamespace(slot=1, cost=D("19000"), quantity=D("0.00019"),
                                   net_target_percent=D("0.35"))
        current = book(datetime.now(UTC))
        self.assertIsNone(plan_order([position], RULES, current, BALANCES, D(20000), D("0.001"), strategy, True))
        self.assertIsNone(plan_order([], RULES, current, {**BALANCES, "ngn_available": "1000"},
                                     D(20000), D("0.001"), strategy, True))
        self.assertEqual(plan_order([position], RULES, book(current.time, 102000000), BALANCES,
                                    D(20000), D("0.001"), strategy, False)[1], "sell")


class AdapterTests(TestCase):
    def test_submission_fields_and_terminal_fee_validation(self):
        adapter = QuidaxOrders()
        order = SimpleNamespace(side="buy", quantity=D(".00002"), limit_price=D("100000000"),
                                exchange_id="exchange-1")
        with patch.object(adapter, "request", return_value={"id": "exchange-1"}) as request:
            self.assertEqual(adapter.submit(KEY, order), "exchange-1")
            import json
            self.assertEqual(json.loads(request.call_args.args[2]), {
                "market": "btcngn", "side": "buy", "ord_type": "limit", "price": "100000000", "volume": "0.00002",
            })

        def amount(unit, value):
            return {"unit": unit, "amount": value}

        fill = {"id": "fill-1", "market": {"id": "btcngn"}, "volume": amount("BTC", ".00002"),
                "price": amount("NGN", "100000000"), "total": amount("NGN", "2000")}
        response = {"id": "exchange-1", "market": {"id": "btcngn"}, "side": "buy",
                    "origin_volume": amount("BTC", ".00002"), "price": amount("NGN", "100000000"),
                    "executed_volume": amount("BTC", ".00002"), "status": "done", "trades_count": 1, "trades": [fill]}
        with patch.object(adapter, "request", return_value=response):
            with self.assertRaises(UncertainOrder):
                adapter.terminal_fills(KEY, order)
            fill["fee"] = amount("NGN", "2")
            self.assertEqual(adapter.terminal_fills(KEY, order), [Fill("fill-1", D(".00002"), D(2000), D(2))])
            response["order_type"] = "limit"
            self.assertEqual(adapter.historic_fills(KEY, "exchange-1", "buy"),
                             [Fill("fill-1", D(".00002"), D(2000), D(2))])
            with self.assertRaises(UncertainOrder):
                adapter.historic_fills(KEY, "exchange-1", "sell")
