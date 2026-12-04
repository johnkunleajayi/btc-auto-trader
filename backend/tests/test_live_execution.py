import json
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.exchange import OrderBook
from app.exchange_accounts import credential_cipher, seal
from app.live_execution import LiveTrader, plan_order
from app.live_models import LiveAccount, LiveExecution, LiveOrder, LivePosition
from app.live_rules import TradingRules
from app.order_diagnostic import CLAIM_ID as DIAGNOSTIC_CLAIM_ID, EXCHANGE_ID as DIAGNOSTIC_EXCHANGE_ID
from app.models import ExchangeAccount, LiveReadinessEvent, PaperSchedule, TradingSettings, User
from app.quidax_orders import ORDERS, Fill, OpenOrder, QuidaxOrders, UncertainOrder
from app.slot1_incident import ACTIVATION_OVERRIDE_EVENT, ADMIN_EVENT, AUDIT, INCIDENT_CLAIM_ID, PRICE, QUANTITY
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
            self.assertEqual(client.get(ROOT).json()["activation_blockers"], [])
            with patch("app.quidax_orders.QuidaxOrders.request") as request:
                response = client.post(ROOT + "/activate", json=confirmation, headers=headers)
                request.assert_not_called()
            self.assertEqual(response.json(), {"enabled": True, "stopped": False})
            self.assertEqual(client.post(ROOT + "/stop").status_code, 403)
            self.assertTrue(client.post(ROOT + "/stop", headers=headers).json()["stopped"])

    def test_fresh_start_keeps_audit_and_separates_later_orders(self):
        self.configure(False)
        self.closed_slot1()
        old_id = str(uuid4())
        with Session(self.engine) as session, session.begin():
            session.add(LivePosition(user_id=1, slot=2, quantity=D(".0001"), cost=D(3000),
                                     net_target_percent=D(".35")))
            session.add(LiveOrder(id=old_id, user_id=1, slot=1, side="buy", state="unknown",
                                  schedule_slot=2, quantity=QUANTITY, limit_price=PRICE,
                                  reserve=D("3999.76"), net_target_percent=D(".35"), fee_rate=D(".001"),
                                  created_at=self.now))
        self.now = datetime(2026, 12, 5, 12, tzinfo=UTC)
        path = ROOT + "/fresh-start"
        body = {"confirm": "retire-live-cycle"}
        wallet = {**BALANCES, "ngn_available": "9000", "ngn_locked": "0", "btc_locked": "0"}
        with self.client() as client, patch("app.live_execution.fetch_balances", return_value=wallet) as read, \
                patch("app.quidax_orders.QuidaxOrders.request") as trading:
            self.assertEqual(client.post(path, json=body).status_code, 401)
            self.login(client)
            self.assertEqual(client.post(path, json=body).status_code, 403)
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            with patch("app.live_execution.fetch_balances", return_value={**wallet, "ngn_locked": "1"}):
                self.assertEqual(client.post(path, json=body, headers=headers).status_code, 409)
            self.assertEqual(client.post(path, json=body, headers=headers).json()["reset"], "applied")
            self.assertEqual(client.post(path, json=body, headers=headers).json()["reset"], "already_applied")
            read.assert_called_once_with(KEY)
            status = client.get(ROOT).json()
            self.assertEqual((status["positions"], status["orders"], status["trades"]), ([], [], []))
            self.assertEqual(D(status["reserved_capital_ngn"]), 0)
            self.assertEqual(D(status["available_capital_ngn"]), 9000)
            self.assertFalse(status["enabled"])
            with Session(self.engine) as session, session.begin():
                self.assertEqual(session.get(LiveOrder, old_id).state, "unknown")
                reset = session.get(LiveReadinessEvent, (1, "live-cycle-reset"))
                self.assertEqual(reset.rules["external_btc"], "1")
                self.assertEqual(reset.rules["positions"][0]["slot"], 2)
                self.assertIsNotNone(session.get(LiveReadinessEvent, (1, ADMIN_EVENT)))
                for slot, side in ((3, "buy"), (4, "sell")):
                    session.add(LiveOrder(id=str(uuid4()), user_id=1, slot=1, side=side, state="settled",
                                          schedule_slot=slot, quantity=QUANTITY, limit_price=PRICE, reserve=D(0),
                                          net_target_percent=D(".35"), fee_rate=D(".001"),
                                          realized_profit=D(12) if side == "sell" else None,
                                          created_at=reset.created_at + timedelta(minutes=slot)))
            self.assertEqual(len(client.get(ROOT).json()["orders"]), 2)
            self.assertEqual(D(client.get(ROOT).json()["realized_profit_ngn"]), 12)
            trading.assert_not_called()

    def closed_slot1(self, *, audit_claim=INCIDENT_CLAIM_ID):
        created = datetime(2026, 12, 4, 1, 13, tzinfo=UTC)
        with Session(self.engine) as session, session.begin():
            session.add(LiveAccount(user_id=1, enabled=False, stopped=True))
            session.add(LiveOrder(id=INCIDENT_CLAIM_ID, user_id=1, slot=1, side="buy",
                                  state="abandoned", schedule_slot=1, quantity=QUANTITY,
                                  limit_price=PRICE, reserve=D("3999.72"), net_target_percent=D(".35"),
                                  fee_rate=D(".001"), created_at=created, settled_at=created + timedelta(hours=1)))
            session.add(LiveReadinessEvent(
                user_id=1, event_key=ADMIN_EVENT, created_at=self.now,
                outcome="administratively_closed",
                rules={"claim_id": audit_claim, "exchange_outcome": "not_independently_established"},
            ))
            session.add(LiveReadinessEvent(user_id=1, event_key="live-order-error",
                                          created_at=self.now, outcome="submission_uncertain",
                                          rules={"order_id": INCIDENT_CLAIM_ID}))

    def test_exact_closed_slot_requires_one_owner_acknowledgement(self):
        self.configure(False)
        self.closed_slot1()
        path = ROOT + "/activate"
        body = {"confirmation": "ENABLE REAL MONEY TRADING"}
        acknowledgement = {**body, "acknowledged_claim": INCIDENT_CLAIM_ID}
        with self.client() as client, patch("app.quidax_orders.QuidaxOrders.request") as exchange:
            self.assertEqual(client.post(path, json=acknowledgement).status_code, 401)
            self.login(client, email="trader@example.test")
            self.assertEqual(client.post(path, json=acknowledgement).status_code, 401)
            self.login(client)
            status = client.get(ROOT).json()
            self.assertEqual(status["positions"], [])
            self.assertEqual(D(status["reserved_capital_ngn"]), 0)
            self.assertEqual(D(status["available_capital_ngn"]), 20000)
            self.assertEqual(D(status["slot_budget_ngn"]), 4000)
            self.assertIsNone(status["last_order_error"])
            self.assertEqual(status["activation_acknowledgement_claim_id"], INCIDENT_CLAIM_ID)
            self.assertEqual(status["activation_blockers"], [])
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            self.assertEqual(client.post(path, json=acknowledgement).status_code, 403)
            self.assertEqual(client.post(path, headers=headers, json=body).status_code, 409)
            self.assertEqual(client.post(path, headers=headers, json={**body, "acknowledged_claim": str(uuid4())}).status_code, 422)
            self.assertEqual(client.post(path, headers=headers, json=acknowledgement).json(),
                             {"enabled": True, "stopped": False})
            self.assertIsNone(client.get(ROOT).json()["activation_acknowledgement_claim_id"])
            self.assertEqual(client.post(ROOT + "/stop", headers=headers).status_code, 200)
            self.assertEqual(client.post(path, headers=headers, json=body).status_code, 200)
            with Session(self.engine) as session, session.begin():
                audit = session.get(LiveReadinessEvent, (1, ADMIN_EVENT))
                authorization = session.get(LiveReadinessEvent, (1, ACTIVATION_OVERRIDE_EVENT))
                self.assertEqual(audit.outcome, "administratively_closed")
                self.assertEqual(audit.rules["exchange_outcome"], "not_independently_established")
                self.assertEqual(authorization.outcome, "owner_authorized")
                self.assertEqual(authorization.rules["claim_id"], INCIDENT_CLAIM_ID)
                session.add(LiveOrder(id=str(uuid4()), user_id=1, slot=2, side="buy", state="unknown",
                                      schedule_slot=2, quantity=QUANTITY, limit_price=PRICE, reserve=D("3999.72"),
                                      net_target_percent=D(".35"), fee_rate=D(".001"), created_at=self.now))
            self.assertEqual(client.post(ROOT + "/stop", headers=headers).status_code, 200)
            self.assertEqual(client.post(path, headers=headers, json=acknowledgement).status_code, 409)
            exchange.assert_not_called()

    def test_acknowledgement_does_not_bypass_a_mismatched_incident(self):
        self.configure(False)
        self.closed_slot1(audit_claim=str(uuid4()))
        with self.client() as client:
            self.login(client)
            status = client.get(ROOT).json()
            self.assertIsNone(status["activation_acknowledgement_claim_id"])
            self.assertTrue(status["activation_blockers"])
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            response = client.post(ROOT + "/activate", headers=headers, json={
                "confirmation": "ENABLE REAL MONEY TRADING", "acknowledged_claim": INCIDENT_CLAIM_ID,
            })
            self.assertEqual(response.status_code, 409)
            with Session(self.engine) as session:
                self.assertIsNone(session.get(LiveReadinessEvent, (1, ACTIVATION_OVERRIDE_EVENT)))

    def test_order_fee_evidence_uses_one_bare_get_and_returns_only_the_verified_fill(self):
        self.configure(False)
        with Session(self.engine) as session, session.begin():
            session.add(LiveOrder(
                id=DIAGNOSTIC_CLAIM_ID, user_id=1, slot=1, side="buy", state="unknown",
                exchange_id=DIAGNOSTIC_EXCHANGE_ID, schedule_slot=1, quantity=D(".00003"),
                limit_price=D("80000000"), reserve=D("2500"), net_target_percent=D(".35"),
                fee_rate=D(".001"), created_at=self.now,
            ))
        path = ROOT + "/incidents/" + DIAGNOSTIC_CLAIM_ID + "/order-detail?fee_evidence=1"
        order = {"id": DIAGNOSTIC_EXCHANGE_ID, "market": {"id": "btcngn"}, "side": "buy",
                 "status": "done", "trades": [{"id": "49993995"}]}
        match = {"id": "49993995", "order_id": DIAGNOSTIC_EXCHANGE_ID, "side": "buy",
                 "fee": {"unit": "BTC", "amount": "0.0000000535400"}, "credited_amount": None,
                 "debited": {"currency": "NGN", "amount": "3995.192010300000"},
                 "user": {"email": "PRIVATE-EMAIL"}, "wallet_id": "PRIVATE-WALLET"}

        def envelope(data):
            return json.dumps({"status": "success", "data": data}).encode()

        with self.client() as client, patch("app.quidax_orders.build_opener") as opener:
            self.assertEqual(client.post(path).status_code, 401)
            self.login(client, email="trader@example.test")
            self.assertEqual(client.post(path).status_code, 401)
            self.login(client)
            self.assertEqual(client.post(path).status_code, 403)
            opener.assert_not_called()
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            transport = opener.return_value.open
            upstream = transport.return_value.__enter__.return_value
            statements = []

            def record_sql(_conn, _cursor, statement, _parameters, _context, _many):
                statements.append(statement.lstrip().split()[0].upper())

            event.listen(self.engine, "before_cursor_execute", record_sql)
            try:
                upstream.read.side_effect = [envelope(order), envelope([{"id": "UNRELATED"}, match])]
                with patch.object(LiveTrader, "reconcile") as reconcile, patch.object(LiveTrader, "settle") as settle:
                    response = client.post(path + "&trade_id=UNRELATED", headers=headers)
                    reconcile.assert_not_called()
                    settle.assert_not_called()
            finally:
                event.remove(self.engine, "before_cursor_execute", record_sql)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(set(statements), {"SELECT"})
            self.assertEqual(transport.call_count, 2)
            requests = [call.args[0] for call in transport.call_args_list]
            self.assertEqual([request.full_url for request in requests],
                             [ORDERS + "/" + DIAGNOSTIC_EXCHANGE_ID, ORDERS.rsplit("/", 1)[0] + "/trades"])
            self.assertTrue(all(req.get_method() == "GET" and req.data is None for req in requests))
            self.assertNotIn("PRIVATE-", response.text)
            self.assertNotIn("UNRELATED", response.text)
            self.assertNotIn(KEY, response.text)
            fields = response.json()["trade"]["fields"]
            self.assertEqual(fields["fee"]["fields"]["amount"]["value"], "0.0000000535400")
            self.assertEqual(fields["debited"]["fields"]["amount"]["value"], "3995.192010300000")
            self.assertEqual(fields["credited_amount"], {"type": "null", "value": None})
            self.assertNotIn("credited_currency", fields)

            for rows, expected in (
                ([], 404),
                ([match, match], 409),
                ([{**match, "order_id": "wrong"}], 409),
                ([{"id": "49993995"}], 409),
                ([{**match, "side": "sell"}], 409),
                ({"trades": [match]}, 502),
            ):
                with self.subTest(expected=expected, rows=rows):
                    upstream.read.side_effect = [envelope(order), envelope(rows)]
                    self.assertEqual(client.post(path, headers=headers).status_code, expected)

            upstream.read.side_effect = [envelope({**order, "trades": []})]
            transport.reset_mock()
            self.assertEqual(client.post(path, headers=headers).status_code, 409)
            self.assertEqual(transport.call_count, 1)
            order_response = transport.return_value
            upstream.read.side_effect = [envelope(order)]
            transport.side_effect = [order_response, HTTPError("https://example.invalid", 500, "PRIVATE", None, None)]
            failed = client.post(path, headers=headers)
            self.assertEqual(failed.status_code, 502)
            self.assertEqual(failed.json()["detail"]["category"], "overloaded")
            self.assertNotIn("PRIVATE", failed.text)
            with Session(self.engine) as session:
                self.assertEqual(session.get(LiveOrder, DIAGNOSTIC_CLAIM_ID).state, "unknown")
                self.assertIsNone(session.get(LivePosition, (1, 1)))
                self.assertEqual(session.scalars(select(LiveExecution)).all(), [])

    def test_temporary_order_detail_get_is_owner_only_scoped_read_only_and_sanitized(self):
        self.configure(False)
        with Session(self.engine) as session, session.begin():
            session.add(LiveOrder(
                id=DIAGNOSTIC_CLAIM_ID, user_id=1, slot=1, side="buy", state="unknown",
                exchange_id=DIAGNOSTIC_EXCHANGE_ID, schedule_slot=1, quantity=D(".00003"),
                limit_price=D("80000000"), reserve=D("2500"),
                net_target_percent=D(".35"), fee_rate=D(".001"), created_at=self.now,
            ))
        payload = (
            '{"status":"success","data":{"id":"' + DIAGNOSTIC_EXCHANGE_ID + '",'
            '"market":{"id":"btcngn","wallet_id":"PRIVATE-WALLET"},"status":"done",'
            '"executed_volume":{"unit":"BTC","amount":3.0000E-5},"trades_count":1,'
            '"user":{"email":"PRIVATE-EMAIL"},"trades":[{"id":"fill-test",'
            '"price":{"unit":"NGN","amount":"80000000.000"},"volume":{"unit":"BTC","amount":"0.0000300"},'
            '"total":null,"fee":{"amount":2.400,"unit":"NGN","wallet":"PRIVATE-WALLET"},'
            '"funds":{"amount":2,"unit":"NGN"},"secret":"PRIVATE-SECRET"}]}}'
        )
        path = ROOT + "/incidents/" + DIAGNOSTIC_CLAIM_ID + "/order-detail"
        with self.client() as client, patch("app.quidax_orders.build_opener") as opener:
            self.assertEqual(client.post(path).status_code, 401)
            self.login(client, email="trader@example.test")
            self.assertEqual(client.post(path).status_code, 401)
            self.login(client)
            self.assertEqual(client.post(path).status_code, 403)
            self.assertEqual(client.get(path).status_code, 405)
            opener.assert_not_called()
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            upstream = opener.return_value.open.return_value.__enter__.return_value
            upstream.read.return_value = payload.encode()
            statements = []

            def record_sql(_conn, _cursor, statement, _parameters, _context, _many):
                statements.append(statement.lstrip().split()[0].upper())

            event.listen(self.engine, "before_cursor_execute", record_sql)
            try:
                with patch.object(LiveTrader, "reconcile") as reconcile, patch.object(LiveTrader, "settle") as settle:
                    response = client.post(path + "?exchange_id=wrong-order", headers=headers)
                    reconcile.assert_not_called()
                    settle.assert_not_called()
            finally:
                event.remove(self.engine, "before_cursor_execute", record_sql)
            self.assertTrue(statements)
            self.assertEqual(set(statements), {"SELECT"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            self.assertEqual(request.full_url, ORDERS + "/" + DIAGNOSTIC_EXCHANGE_ID)
            self.assertEqual(opener.return_value.open.call_count, 1)
            self.assertNotIn("PRIVATE-", response.text)
            self.assertNotIn(KEY, response.text)
            order = response.json()["order"]["fields"]
            self.assertEqual(order["executed_volume"]["fields"]["amount"], {"type": "number", "value": "3.0000E-5"})
            self.assertEqual(order["trades_count"], {"type": "number", "value": "1"})
            fill = order["trades"]["items"][0]["fields"]
            self.assertEqual(fill["price"]["fields"]["amount"], {"type": "string", "value": "80000000.000"})
            self.assertEqual(fill["fee"]["fields"]["amount"], {"type": "number", "value": "2.400"})
            self.assertEqual(fill["total"], {"type": "null", "value": None})
            self.assertNotIn("market", fill)
            upstream.read.return_value = payload.replace(DIAGNOSTIC_EXCHANGE_ID, "wrong-order").encode()
            self.assertEqual(client.post(path, headers=headers).status_code, 502)
            other = ROOT + "/incidents/" + str(uuid4()) + "/order-detail"
            self.assertEqual(client.post(other, headers=headers).status_code, 404)
            self.assertEqual(opener.return_value.open.call_count, 2)
            with Session(self.engine) as session:
                self.assertEqual(session.get(LiveOrder, DIAGNOSTIC_CLAIM_ID).state, "unknown")
                self.assertIsNone(session.get(LivePosition, (1, 1)))
                self.assertEqual(session.scalars(select(LiveExecution)).all(), [])

    def test_slot1_inspection_requires_owner_csrf_and_preserves_claim(self):
        self.configure(False)
        with Session(self.engine) as session, session.begin():
            session.add(LiveAccount(user_id=1, enabled=True, stopped=True))
            session.add(LiveOrder(id=INCIDENT_CLAIM_ID, user_id=1, slot=1, side="buy",
                                  state="unknown", schedule_slot=1, quantity=QUANTITY,
                                  limit_price=PRICE, reserve=D("3999.72"), net_target_percent=D(".35"),
                                  fee_rate=D(".001"), created_at=datetime(2026, 12, 4, 1, 13, tzinfo=UTC)))

        path = ROOT + "/incidents/" + INCIDENT_CLAIM_ID + "/inspect"
        evidence = {"possible_orders": 0, "possible_fills": 0, "wallets_stable": True,
                    "wallets_unlocked": True, "raw_balance": "private"}
        with self.client() as client, patch("app.live_execution.review_exchange", return_value=evidence) as review:
            self.assertEqual(client.post(path).status_code, 401)
            self.assertEqual(client.post(path + "?diagnostic=1").status_code, 401)
            self.login(client, email="trader@example.test")
            self.assertEqual(client.post(path).status_code, 401)
            self.login(client)
            self.assertEqual(client.post(path).status_code, 403)
            self.assertEqual(client.post(path + "?diagnostic=1").status_code, 403)
            review.assert_not_called()
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            with patch("app.live_execution.diagnose_exchange_history", return_value={"upstream_http_status": 200}) as diagnostic:
                response = client.post(path + "?diagnostic=1", headers=headers)
                self.assertEqual(response.json(), {"claim_id": INCIDENT_CLAIM_ID, "status": "unresolved",
                                                   "diagnostic": {"upstream_http_status": 200}})
                diagnostic.assert_called_once_with(KEY)
                review.assert_not_called()
            response = client.post(path, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(response.json(), {"claim_id": INCIDENT_CLAIM_ID, "status": "unresolved",
                                               "possible_orders": 0, "possible_fills": 0,
                                               "wallets_stable": True, "wallets_unlocked": True})
            review.assert_called_once_with(KEY)
            with Session(self.engine) as session:
                claim = session.get(LiveOrder, INCIDENT_CLAIM_ID)
                self.assertEqual((claim.state, claim.exchange_id, claim.reserve.quantize(D(".01"))), ("unknown", None, D("3999.72")))
                self.assertIsNone(session.get(LiveReadinessEvent, (1, AUDIT)))
                self.assertTrue(session.get(LiveAccount, 1).stopped)

    def test_live_dashboard_reports_verified_entry_and_live_only_totals(self):
        self.configure(True)
        with self.client() as client:
            self.login(client)
            empty = client.get(ROOT).json()
            self.assertEqual(empty["mode"], "active")
            self.assertEqual(empty["positions"], [])
            self.assertEqual(empty["position_limit"], 5)
            self.assertEqual(D(empty["realized_profit_ngn"]), 0)
            self.assertEqual(empty["slot_budget_ngn"], "4000.00")
            with Session(self.engine) as session, session.begin():
                session.add(LivePosition(user_id=1, slot=1, quantity=D(".00002"),
                                         cost=D(2002), net_target_percent=D(".35")))
                session.add(LiveOrder(id="settled-buy", user_id=1, slot=1, side="buy", state="settled",
                                      schedule_slot=1, quantity=D(".00002"), limit_price=D(100000000),
                                      reserve=D(2002), net_target_percent=D(".35"), fee_rate=D(".001"),
                                      created_at=self.now, settled_at=self.now))
                session.flush()
                session.add(LiveExecution(order_id="settled-buy", exchange_trade_id="filled-buy",
                                          quantity=D(".00002"), gross=D(2000), fee=D(2)))
            result = client.get(ROOT).json()
            self.assertEqual(D(result["btc_held"]).quantize(D(".00000001")), D(".00002000"))
            self.assertEqual(D(result["committed_capital_ngn"]), D(2002))
            position, = result["positions"]
            # SQLite's extreme Numeric precision differs slightly from PostgreSQL.
            self.assertEqual(D(position["average_entry_ngn"]).quantize(D(".01")), D("100000000.00"))
            self.assertGreater(D(position["indicative_sell_target_ngn"]), D("100000000"))
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": client.get("/api/status").json()["csrf_token"]}
            target = ROOT + "/positions/1/sell-target?opening_id="
            payload = {"target_ngn": "105000000.00"}
            self.assertEqual(client.put(target + "stale", json=payload, headers=headers).status_code, 409)
            self.assertEqual(client.put(target + "settled-buy", json=payload, headers=headers).json()["custom_target_ngn"],
                             "105000000.00")
            self.assertEqual(client.delete(target + "settled-buy", headers=headers).json()["custom_target_ngn"], None)


    def test_authorization_rejection_stops_and_exposes_actionable_error(self):
        self.configure(True)
        orders = Mock()
        orders.submit.side_effect = UncertainOrder(category="forbidden")
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
        self.assertEqual(trader.estimated_fee_rate(), D(".001"))
        self.settings.quidax_live_fee_percent = D(".2")
        self.assertEqual(trader.estimated_fee_rate(), D(".002"))
        with patch("app.live_execution.fetch_trading_rules", return_value=RULES), patch(
            "app.live_execution.fetch_balances", return_value=BALANCES
        ):
            for midpoint, outcome in ((100000000, "insufficient_observations"), (99300000, "insufficient_observations"),
                                      (99600000, "order_rejected"), (99700000, "disabled")):
                self.assertEqual(trader.cycle(int(self.now.timestamp()), book(self.now, midpoint)), outcome)
                self.now += timedelta(minutes=15)
        orders.submit.assert_called_once()
        with self.client() as client:
            self.login(client)
            status = client.get(ROOT).json()
            self.assertEqual(status["mode"], "stopped")
            self.assertEqual(status["last_order_error"], "order_forbidden")
            self.assertEqual(status["authorized_capital_ngn"], "20000.00")
            self.assertEqual(status["slot_budget_ngn"], "4000.00")
            self.assertEqual(status["orders"][0]["state"], "abandoned")

    def test_missing_actual_fee_stops_without_recording_profit(self):
        self.configure(True)
        claim = str(uuid4())
        with Session(self.engine) as session, session.begin():
            session.add(LiveOrder(id=claim, user_id=1, slot=1, side="sell", state="submitted",
                                  exchange_id="exchange-1", schedule_slot=int(self.now.timestamp()),
                                  quantity=D(".00002"), limit_price=D("100000000"), reserve=D(0),
                                  net_target_percent=D(".35"), fee_rate=D(".001"), created_at=self.now))
        orders = Mock()
        orders.terminal_fills.side_effect = UncertainOrder(category="fee_unverified")
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
        self.assertEqual(trader.cycle(int(self.now.timestamp()), None), "fee_unverified")
        orders.submit.assert_not_called()
        with Session(self.engine) as session:
            order = session.get(LiveOrder, claim)
            self.assertEqual(order.state, "unknown")
            self.assertIsNone(order.realized_profit)
            self.assertTrue(session.get(LiveAccount, 1).stopped)
            self.assertIsNone(session.scalar(select(LiveExecution)))
        with self.client() as client:
            self.login(client)
            self.assertEqual(client.get(ROOT).json()["last_order_error"], "fee_unverified")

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

    def test_retry_after_paper_commit_runs_live_once(self):
        self.configure(True)
        self.settings.cron_secret = type(self.settings.cron_secret)("test-schedule")
        headers = {"Authorization": "Bearer test-schedule", "ce-vssschedulename": "paper-trading",
                   "ce-vssscheduledat": self.now.isoformat()}
        with self.client() as client, patch("app.exchange.QuidaxMarketData.order_book", return_value=book(self.now)):
            with patch("app.live_execution.LiveTrader.cycle", side_effect=OperationalError("hidden SQL", {}, Exception())):
                self.assertEqual(client.post("/api/paper/tick", headers=headers).status_code, 503)
            with patch("app.live_execution.LiveTrader.cycle", autospec=True, side_effect=LiveTrader.cycle) as cycle:
                replay = client.post("/api/paper/tick", headers=headers)
                self.assertEqual(replay.json(), {"status": "duplicate_or_old", "live": "insufficient_observations"})
                self.assertEqual(client.post("/api/paper/tick", headers=headers).json(), {"status": "duplicate_or_old"})
                cycle.assert_called_once()

    def test_delayed_schedule_records_live_outcome_and_keeps_paper_slot(self):
        self.configure(True)
        scheduled_at = self.now
        self.now += timedelta(minutes=13, seconds=29)
        self.settings.cron_secret = type(self.settings.cron_secret)("test-schedule")
        headers = {"Authorization": "Bearer test-schedule", "ce-vssschedulename": "paper-trading",
                   "ce-vssscheduledat": scheduled_at.isoformat()}
        with self.client() as client, patch("app.exchange.QuidaxMarketData.order_book", return_value=book(self.now)), patch(
            "app.quidax_orders.QuidaxOrders.submit"
        ) as submit:
            self.assertEqual(client.post("/api/paper/tick", headers=headers).json(),
                             {"status": "processed", "live": "insufficient_observations"})
            self.login(client)
            check = client.get(ROOT).json()["last_schedule_check"]
            self.assertEqual(check["scheduled_at"], scheduled_at.isoformat())
            self.assertEqual(check["checked_at"], self.now.isoformat())
            self.assertEqual(check["live_result"], "insufficient_observations")
            self.assertEqual(check["paper_result"], "processed")
            with Session(self.engine) as session:
                self.assertEqual(session.get(PaperSchedule, 1).last_slot, int(scheduled_at.timestamp()))
            submit.assert_not_called()

    def test_live_database_failure_is_visible_after_paper_succeeds(self):
        self.configure(True)
        self.settings.cron_secret = type(self.settings.cron_secret)("test-schedule")
        headers = {"Authorization": "Bearer test-schedule", "ce-vssschedulename": "paper-trading",
                   "ce-vssscheduledat": self.now.isoformat()}
        with self.client() as client, patch("app.exchange.QuidaxMarketData.order_book", return_value=book(self.now)), patch(
            "app.live_execution.LiveTrader.cycle", side_effect=OperationalError("hidden SQL", {}, Exception())
        ):
            response = client.post("/api/paper/tick", headers=headers)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("hidden SQL", response.text)
            self.login(client)
            check = client.get(ROOT).json()["last_schedule_check"]
            self.assertEqual(check["live_result"], "database_unavailable")
            self.assertEqual(check["paper_result"], "processed")
            self.assertEqual(client.get("/api/exchange/readiness").json()["last_dry_run"], None)

    def test_scheduler_claim_fills_exit_and_ambiguous_submission(self):
        self.configure(True)
        orders = Mock()
        orders.submit.return_value = "exchange-1"
        orders.find_candidate.return_value = "possible-only"
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)

        def tick(midpoint):
            return trader.cycle(int(self.now.timestamp()), book(self.now, midpoint))

        def next_tick(midpoint):
            self.now += timedelta(minutes=15)
            return tick(midpoint)

        with patch("app.live_execution.fetch_trading_rules", return_value=RULES), patch(
            "app.live_execution.fetch_balances", return_value=BALANCES
        ):
            self.assertEqual(tick(100000000), "insufficient_observations")
            self.assertEqual(next_tick(99300000), "insufficient_observations")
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
            orders.find_candidate.assert_called_once()
            orders.cancel.assert_not_called()
            with Session(self.engine) as session:
                self.assertTrue(session.get(LiveAccount, 1).stopped)
                self.assertEqual(len(session.scalars(select(LiveExecution)).all()), 1)

    def test_actual_parser_reconciles_pending_partial_and_terminal_then_sells_with_buying_paused(self):
        self.configure(True)
        self.settings.live_order_timeout_minutes = 120
        buy_id = str(uuid4())
        quantity = D("0.00002")

        def money(unit, number):
            return {"unit": unit, "amount": str(number)}

        def detail(exchange_id, side, status, executed, price, trade_id, requested=None):
            rows = []
            if status == "done":
                rows.append({"id": trade_id,
                             "volume": money("BTC", executed), "price": money("NGN", price),
                             "total": money("NGN", D(price) * executed), "fee": money("NGN", "2")})
                if side == "sell":
                    rows[0]["market"] = {"id": "btcngn"}
            return {"id": exchange_id, "market": {"id": "btcngn"}, "side": side, "status": status,
                    "origin_volume": money("BTC", requested if requested is not None else quantity), "price": money("NGN", price),
                    "executed_volume": money("BTC", executed), "trades_count": str(len(rows)), "trades": rows}

        with Session(self.engine) as session, session.begin():
            session.get(LiveAccount, 1).buying = False
            session.add(LiveOrder(id=buy_id, user_id=1, slot=1, side="buy", state="unknown",
                                  exchange_id="accepted-buy", schedule_slot=1, quantity=quantity,
                                  limit_price=D(100000000), reserve=D(2003), net_target_percent=D(".35"),
                                  fee_rate=D(".001"), created_at=self.now))
        existing_buy = [
            UncertainOrder(category="not_found"),
            detail("accepted-buy", "buy", "wait", D(0), 100000000, ""),
            detail("accepted-buy", "buy", "partial_active", D(".00001"), 100000000, ""),
            detail("accepted-buy", "buy", "done", quantity, 100000000, "buy-fill"),
        ]
        sell_price = sell_quantity = None

        def exchange(_key, url, data=None):
            nonlocal sell_price, sell_quantity
            if url == ORDERS + "/accepted-buy":
                self.assertIsNone(data)
                result = existing_buy.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result
            if url == ORDERS:
                fields = json.loads(data)
                self.assertEqual(fields["side"], "sell")
                sell_price = D(fields["price"])
                sell_quantity = D(fields["volume"])
                return {"id": "accepted-sell", "status": "wait"}
            self.assertEqual(url, ORDERS + "/accepted-sell")
            self.assertIsNone(data)
            return detail("accepted-sell", "sell", "done", sell_quantity, sell_price, "sell-fill", sell_quantity)

        adapter = QuidaxOrders()
        with patch.object(adapter, "request", side_effect=exchange) as transport, patch(
            "app.live_execution.fetch_trading_rules", return_value=RULES
        ), patch("app.live_execution.fetch_balances", return_value=BALANCES):
            trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=adapter)

            def run(advance=False):
                if advance:
                    self.now += timedelta(minutes=15)
                return trader.cycle(int(self.now.timestamp()), book(self.now, 102000000))

            self.assertEqual(run(), "reconciliation_blocked")
            self.assertEqual(run(), "recovery_backoff")
            self.assertEqual(run(True), "open_at_exchange")
            self.assertEqual(run(True), "open_at_exchange")
            with Session(self.engine) as session:
                self.assertIsNone(session.get(LivePosition, (1, 1)))
                self.assertEqual(session.get(LiveOrder, buy_id).state, "submitted")
            self.assertEqual(run(True), "reconciled")
            self.assertEqual(run(), "duplicate")
            with Session(self.engine) as session, session.begin():
                position = session.get(LivePosition, (1, 1))
                self.assertEqual((position.quantity, position.cost), (quantity, D(2002)))
                self.assertFalse(trader.settle(session, session.get(LiveOrder, buy_id),
                                               [Fill("buy-fill", quantity, D(2000), D(2))]))
                with self.assertRaises(UncertainOrder):
                    trader.settle(session, session.get(LiveOrder, buy_id),
                                  [Fill("buy-fill", quantity, D(2000), D(3))])
            self.assertEqual(run(True), "submitted")
            self.assertEqual(run(True), "reconciled")
            self.assertEqual(run(), "duplicate")
        self.assertEqual(sum(len(call.args) == 3 for call in transport.call_args_list), 1)
        with Session(self.engine) as session:
            position = session.get(LivePosition, (1, 1))
            self.assertEqual(position.quantity.quantize(D(".00000001")), quantity - sell_quantity)
            self.assertEqual(position.cost.quantize(D(".01")), D("2.00"))
            self.assertEqual(len(session.scalars(select(LiveExecution)).all()), 2)
            sell = session.scalar(select(LiveOrder).where(LiveOrder.side == "sell"))
            self.assertEqual(sell.realized_profit.quantize(D(".01")), D("35.96"))

    def test_production_fill_accepts_exact_total_but_requires_fee_and_movement_evidence(self):
        adapter = QuidaxOrders()
        claim = SimpleNamespace(exchange_id="existing-order", side="buy", quantity=D(".00005354"),
                                limit_price=D("74631275"))

        def amount(unit, value):
            return {"unit": unit, "amount": value}

        gross = amount("NGN", "3995.19201030000000000000000000000000")
        volume = amount("BTC", "0.0000535400000000")
        row = {"id": "49993995", "market": {"id": None, "base_unit": "BTC", "quote_unit": "NGN"},
               "volume": volume, "price": amount("NGN", "74620695.0000000000000000"), "total": gross}
        detail = {"id": claim.exchange_id, "market": {"id": "btcngn"}, "side": "buy", "status": "done",
                  "origin_volume": volume, "executed_volume": volume, "price": amount("NGN", "74631275"),
                  "done_at": None, "trades_count": "1", "trades": [row]}
        with self.assertRaises(UncertainOrder) as missing:
            adapter.parse_terminal_fills(detail, claim)
        self.assertEqual(missing.exception.category, "fee_unverified")
        row["fee"] = amount("BTC", "0.0000000535")
        with self.assertRaises(UncertainOrder):
            adapter.parse_terminal_fills(detail, claim)
        # Synthetic attributed movements demonstrate the contract. They are not production evidence.
        row["credited"] = amount("BTC", "0.0000534865")
        row["debited"] = gross
        fill, = adapter.parse_terminal_fills(detail, claim)
        self.assertEqual((fill.fee, fill.fee_currency), (D(".0000000535"), "BTC"))
        self.assertEqual((fill.btc_movement("buy"), fill.ngn_movement("buy")), (D(".0000534865"), D("3995.1920103")))
        del row["fee"]
        self.assertEqual(adapter.parse_terminal_fills(detail, claim), [fill])
        row["credited"] = amount("BTC", "0.00005348650000000001")
        with self.assertRaises(UncertainOrder):
            adapter.parse_terminal_fills(detail, claim)
        detail.update(status="cancel", executed_volume=amount("BTC", "0.000000000000000000000"),
                      trades=None, trades_count="0")
        self.assertEqual(adapter.parse_terminal_fills(detail, claim), [])

    def test_btc_sell_fee_consumes_additional_basis_and_replay_is_exact(self):
        self.configure(True)
        claim = str(uuid4())
        trader = LiveTrader(self.engine, self.settings, lambda: self.now)
        fill = Fill("sell-fill-btc-fee", D(".00001"), D(1020), D(".00000001"), "BTC")
        with Session(self.engine) as session, session.begin():
            session.add(LivePosition(user_id=1, slot=1, quantity=D(".00002"), cost=D(2000),
                                     net_target_percent=D(".35")))
            order = LiveOrder(id=claim, user_id=1, slot=1, side="sell", state="submitted",
                              exchange_id="known-sell", schedule_slot=1, quantity=D(".00001"),
                              limit_price=D(102000000), reserve=D(0), net_target_percent=D(".35"),
                              fee_rate=D(".001"), created_at=self.now)
            session.add(order)
            trader.settle(session, order, [fill])
        with Session(self.engine) as session, session.begin():
            order = session.get(LiveOrder, claim)
            self.assertFalse(trader.settle(session, order, [fill]))
            position = session.get(LivePosition, (1, 1))
            self.assertEqual(position.quantity.quantize(D(".00000001")), D(".00000999"))
            self.assertEqual(position.cost.quantize(D(".01")), D("999.00"))
            self.assertEqual(order.realized_profit.quantize(D(".01")), D("19.00"))
            execution, = session.scalars(select(LiveExecution)).all()
            self.assertEqual(execution.fee_currency, "BTC")
            self.assertEqual(execution.fee.quantize(D(".00000001")), D(".00000001"))

    def test_paper_failure_still_reconciles_recorded_live_order(self):
        self.configure(True)
        self.settings.cron_secret = type(self.settings.cron_secret)("test-schedule")
        headers = {"Authorization": "Bearer test-schedule", "ce-vssschedulename": "paper-trading",
                   "ce-vssscheduledat": self.now.isoformat()}
        with self.client() as client, patch("app.paper.PaperLedger.scheduled_tick", side_effect=RuntimeError), patch(
            "app.live_execution.LiveTrader.cycle", return_value="reconciled",
        ) as cycle:
            response = client.post("/api/paper/tick", headers=headers)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()["detail"]["live"], "reconciled")
            cycle.assert_called_once_with(int(self.now.timestamp()), None)

    def test_known_terminal_buy_fee_gap_allows_only_other_slot_sell(self):
        self.configure(True)
        reserved = str(uuid4())
        with Session(self.engine) as session, session.begin():
            session.add(LiveOrder(id=reserved, user_id=1, slot=1, side="buy", state="submitted",
                                  exchange_id="verified-buy", schedule_slot=1, quantity=D(".00002"),
                                  limit_price=D(100000000), reserve=D(2003), net_target_percent=D(".35"),
                                  fee_rate=D(".001"), created_at=self.now))
            session.add(LivePosition(user_id=1, slot=2, quantity=D(".00002"), cost=D(2000),
                                     net_target_percent=D(".35")))
        orders = Mock()
        orders.terminal_fills.side_effect = UncertainOrder(category="fee_unverified")
        orders.submit.return_value = "verified-sell"
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
        with patch("app.live_execution.fetch_trading_rules", return_value=RULES), patch(
            "app.live_execution.fetch_balances", return_value=BALANCES,
        ):
            self.assertEqual(trader.cycle(int(self.now.timestamp()), book(self.now, 102000000)), "submitted")
        orders.submit.assert_called_once()
        with Session(self.engine) as session:
            sell = session.scalar(select(LiveOrder).where(LiveOrder.side == "sell"))
            self.assertEqual(sell.slot, 2)
            self.assertEqual(session.get(LiveOrder, reserved).reserve, D(2003))
            self.assertIsNone(session.get(LivePosition, (1, 1)))

    def test_ambiguous_submission_is_sent_once_but_read_has_a_bounded_retry(self):
        adapter = QuidaxOrders()
        claim = SimpleNamespace(side="buy", quantity=D(".00002"), limit_price=D(100000000))
        with patch.object(adapter, "_request", side_effect=UncertainOrder(category="network")) as transport:
            with self.assertRaises(UncertainOrder):
                adapter.submit(KEY, claim)
            self.assertEqual(transport.call_count, 1)
            self.assertIsNotNone(transport.call_args.args[2])
        with patch.object(adapter, "_request", side_effect=[
            UncertainOrder(category="network"), {"id": "accepted"},
        ]) as transport, patch("app.quidax_orders.sleep"):
            self.assertEqual(adapter.request(KEY, ORDERS + "/accepted"), {"id": "accepted"})
            self.assertEqual(transport.call_count, 2)
            self.assertTrue(all(action.args[2] is None for action in transport.call_args_list))

    def test_fill_market_is_optional_but_cannot_contradict_verified_order(self):
        adapter = QuidaxOrders()
        order = SimpleNamespace(exchange_id="accepted", side="buy", quantity=D(".00002"), limit_price=D(100000000))
        volume = {"amount": ".00002", "unit": "BTC"}
        price = {"amount": "100000000", "unit": "NGN"}
        fill = {"id": "fill-1", "volume": volume, "price": price,
                "total": {"amount": "2000", "unit": "NGN"}, "fee": {"amount": "2", "unit": "NGN"}}
        data = {"id": "accepted", "market": {"id": "btcngn"}, "side": "buy", "status": "done",
                "origin_volume": volume, "executed_volume": volume, "price": price, "trades_count": "1"}
        expected = [Fill("fill-1", order.quantity, D(2000), D(2))]
        for metadata in ({}, {"market": None}, {"market": "btcngn"},
                         {"market": {"base_unit": "BTC", "quote_unit": "NGN"}}):
            with self.subTest(metadata=metadata):
                self.assertEqual(adapter.parse_terminal_fills({**data, "trades": [{**fill, **metadata}]}, order),
                                 expected)
        for market in ("btcusdt", {"id": "ethngn"}, {"quote_unit": "USDT"}, []):
            with self.subTest(market=market), self.assertRaises(UncertainOrder) as error:
                adapter.parse_terminal_fills({**data, "trades": [{**fill, "market": market}]}, order)
            self.assertEqual(error.exception.field, "trades.market.id")
        with self.assertRaises(UncertainOrder) as error:
            adapter.parse_terminal_fills({**data, "market": {"id": "btcusdt"}, "trades": [fill]}, order)
        self.assertEqual(error.exception.field, "market.id")

    def test_normalizer_reports_safe_field_for_incomplete_or_conflicting_evidence(self):
        adapter = QuidaxOrders()
        order = SimpleNamespace(exchange_id="accepted", side="buy", quantity=D(".00002"), limit_price=D(100000000))
        volume = {"amount": ".00002", "unit": "BTC"}
        price = {"amount": "100000000", "unit": "NGN"}
        fill = {"id": "private-fill", "market": {"id": "btcngn"}, "volume": volume,
                "price": price, "total": {"amount": "2000", "unit": "NGN"}}
        data = {"id": "accepted", "market": {"id": "btcngn"}, "side": "buy", "status": "done",
                "origin_volume": volume, "executed_volume": volume, "price": price, "trades_count": "1"}
        cases = (
            ({**data, "id": "private-id"}, "order_identity_mismatch", "id"),
            (data, "fill_evidence_incomplete", "trades"),
            ({**data, "trades": [fill]}, "fee_unverified", "trades.fee"),
            ({**data, "trades": [{**fill, "total": {"amount": "1999", "unit": "NGN"}}]},
             "fill_values_invalid", "trades.total"),
            ({**data, "trades_count": "2", "trades": [dict(fill, fee={"amount": "2", "unit": "NGN"})] * 2},
             "fill_values_invalid", "trades.id"),
        )
        for payload, category, field in cases:
            with self.subTest(field=field), self.assertRaises(UncertainOrder) as error:
                try:
                    adapter.parse_terminal_fills(payload, order)
                except UncertainOrder as exc:
                    self.assertEqual((exc.category, exc.field), (category, field))
                    self.assertNotIn("private", str(exc))
                    raise

    def test_transient_reconciliation_recovers_after_restart_and_respects_stop(self):
        for owner_stopped in (False, True):
            with self.subTest(owner_stopped=owner_stopped):
                if owner_stopped:
                    self.doCleanups()
                    self.setUp()
                self.configure(True)
                with Session(self.engine) as session, session.begin():
                    session.add(LiveOrder(id=str(uuid4()), user_id=1, slot=1, side="buy", state="submitted",
                                          exchange_id="verified-id", schedule_slot=int(self.now.timestamp()),
                                          quantity=D(".00002"), limit_price=D(100000000), reserve=D(2003),
                                          net_target_percent=D(".35"), fee_rate=D(".001"), created_at=self.now))
                orders = Mock()
                orders.terminal_fills.side_effect = [
                    UncertainOrder(category="rate_limited"),
                    OpenOrder("partial_active", D(".00001")),
                    [Fill("verified-fill", D(".00001"), D(1000), D(1))],
                ]
                trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
                self.assertEqual(trader.cycle(int(self.now.timestamp()), None), "reconciliation_blocked")
                restarted = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
                self.assertEqual(restarted.cycle(int(self.now.timestamp()), None), "recovery_backoff")
                self.now += timedelta(minutes=15)
                self.assertEqual(restarted.cycle(int(self.now.timestamp()), None), "open_at_exchange")
                with Session(self.engine) as session, session.begin():
                    if owner_stopped:
                        state = session.get(LiveAccount, 1)
                        state.enabled, state.stopped = False, True
                self.now += timedelta(minutes=15)
                self.assertEqual(restarted.cycle(int(self.now.timestamp()), None), "reconciled")
                with Session(self.engine) as session:
                    self.assertEqual(session.get(LiveAccount, 1).enabled, not owner_stopped)
                    self.assertEqual(session.get(LiveAccount, 1).stopped, owner_stopped)
                    self.assertEqual(session.get(LivePosition, (1, 1)).cost, D(1001))
                orders.submit.assert_not_called()

    def test_timed_out_order_keeps_reserve_until_cancellation_is_confirmed(self):
        self.configure(True)
        claim = str(uuid4())
        with Session(self.engine) as session, session.begin():
            session.add(LiveOrder(id=claim, user_id=1, slot=1, side="buy", state="submitted",
                                  exchange_id="known-id", schedule_slot=1, quantity=D(".00002"),
                                  limit_price=D(100000000), reserve=D(2002), net_target_percent=D(".35"),
                                  fee_rate=D(".001"), created_at=self.now - timedelta(minutes=31)))
        orders = Mock()
        orders.terminal_fills.side_effect = [OpenOrder("wait", D(0)), OpenOrder("pending_cancel", D(0)), []]
        trader = LiveTrader(self.engine, self.settings, lambda: self.now, orders=orders)
        self.assertEqual(trader.cycle(int(self.now.timestamp()), None), "cancellation_requested")
        orders.cancel.assert_called_once_with(KEY, "known-id")
        with Session(self.engine) as session:
            self.assertEqual(session.get(LiveOrder, claim).state, "submitted")
            self.assertIsNone(session.get(LivePosition, (1, 1)))
        self.now += timedelta(minutes=15)
        self.assertEqual(trader.cycle(int(self.now.timestamp()), None), "open_at_exchange")
        self.now += timedelta(minutes=15)
        self.assertEqual(trader.cycle(int(self.now.timestamp()), None), "reconciled")
        with Session(self.engine) as session:
            self.assertEqual(session.get(LiveOrder, claim).state, "settled")
            self.assertIsNone(session.get(LivePosition, (1, 1)))
        orders.cancel.assert_called_once()
        orders.submit.assert_not_called()

    def test_live_controls_require_csrf_and_do_not_change_paper_controls(self):
        self.configure(True)
        with self.client() as client:
            self.login(client)
            change = {"side": "buying", "enabled": "false"}
            self.assertEqual(client.post(ROOT + "/controls", json=change).status_code, 403)
            paper_before = client.get("/api/status").json()
            headers = {"Origin": test_owner.ORIGIN, "X-CSRF-Token": paper_before["csrf_token"]}
            self.assertEqual(client.post(ROOT + "/controls", headers=headers, json=change).json(),
                             {"buying": False, "selling": True})
            self.assertEqual(client.get(ROOT).json()["controls"], {"buying": False, "selling": True})
            self.assertEqual(client.get("/api/status").json()["controls"], paper_before["controls"])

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
        self.assertIsNone(plan_order([position], RULES, current, BALANCES, D(20000), D("0.001"), strategy, True, self.settings.max_spread_percent))
        self.assertIsNone(plan_order([], RULES, current, {**BALANCES, "ngn_available": "1000"},
                                     D(20000), D("0.001"), strategy, True, self.settings.max_spread_percent))
        self.assertEqual(plan_order([position], RULES, book(current.time, 102000000), BALANCES,
                                    D(20000), D("0.001"), strategy, False, self.settings.max_spread_percent)[1], "sell")


class AdapterTests(TestCase):
    def test_read_only_retry_never_retries_a_submission(self):
        adapter = QuidaxOrders()
        for data, count in ((None, 2), (b"order", 1)):
            with patch.object(adapter, "_request", side_effect=UncertainOrder(category="network")) as request, patch(
                "app.quidax_orders.sleep"
            ):
                with self.assertRaises(UncertainOrder):
                    adapter.request(KEY, "https://example.invalid", data)
                self.assertEqual(request.call_count, count)

    def test_history_candidate_requires_exact_economics_and_time(self):
        adapter = QuidaxOrders()
        now = datetime(2026, 12, 4, 1, 13, tzinfo=UTC)
        order = SimpleNamespace(side="buy", quantity=D(".00005179"), limit_price=D(77152267), created_at=now)
        row = {"id": "candidate", "created_at": now.isoformat(), "market": {"id": "btcngn"},
               "side": "buy", "order_type": "limit",
               "origin_volume": {"unit": "BTC", "amount": ".00005179"},
               "price": {"unit": "NGN", "amount": "77152267"}}
        with patch.object(adapter, "request", return_value=[row]) as read:
            self.assertEqual(adapter.find_candidate(KEY, order, 0), "candidate")
            self.assertEqual(len(read.call_args.args), 2)
            self.assertIn("state=wait", read.call_args.args[1])
            read.return_value.append({**row, "id": "another"})
            self.assertIsNone(adapter.find_candidate(KEY, order, 0))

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
