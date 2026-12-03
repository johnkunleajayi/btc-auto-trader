from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.exchange import OrderBook
from app.main import create_app
from app.models import OWNER_EMAIL, Base, Position, TradingSettings, User
from app.paper import PaperLedger

ORIGIN = "https://paper.example.test"


class OwnerTests(TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session, session.begin():
            session.add_all([
                User(id=1, email=OWNER_EMAIL, role="owner", active=True),
                User(id=2, email="trader@example.test", role="trader", active=False),
            ])
        self.settings = Settings(_env_file=None, database_url="postgresql://unused/local",
                                 cron_secret="test-cron", google_client_id="test-client",
                                 google_client_secret="test-google-secret", session_secret="s" * 32,
                                 frontend_origin=ORIGIN, trading_capital_ngn=100000)
        self.now = datetime.now(UTC)

    @contextmanager
    def client(self):
        with patch("app.main.database_engine", return_value=self.engine):
            app = create_app(self.settings, clock=lambda: self.now)
        with TestClient(app, base_url=ORIGIN) as client:
            yield client

    def login(self, client, *, email=OWNER_EMAIL, valid_state=True, subject="owner-sub"):
        start = client.get("/api/auth/google", follow_redirects=False)
        self.assertIn("HttpOnly", start.headers["set-cookie"])
        self.assertIn("Secure", start.headers["set-cookie"])
        query = parse_qs(urlsplit(start.headers["location"]).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        with patch("app.auth.google_claims", return_value={
            "email": email, "email_verified": True, "sub": subject, "nonce": query["nonce"][0],
        }) as exchange:
            response = client.get("/api/auth/google/callback", params={
                "code": "test", "state": query["state"][0] if valid_state else "wrong",
            }, follow_redirects=False)
            if not valid_state:
                exchange.assert_not_called()
        return response

    def test_google_owner_session_csrf_controls_and_logout(self):
        with self.client() as client:
            self.assertEqual(client.get("/api/status").status_code, 401)
            self.assertEqual(self.login(client, email="trader@example.test").headers["location"], ORIGIN + "/?signin=denied")
            self.assertEqual(self.login(client, valid_state=False).headers["location"], ORIGIN + "/?signin=denied")
            response = self.login(client)
            self.assertEqual(response.headers["location"], ORIGIN + "/")
            self.assertIn("__Host-btc-session", response.headers["set-cookie"])
            status = client.get("/api/status").json()
            self.assertEqual(status["controls"], {"buying": False, "selling": False})
            data = {"side": "buying", "enabled": True}
            self.assertEqual(client.post("/api/controls", json=data).status_code, 403)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": status["csrf_token"]}
            self.assertEqual(client.post("/api/controls", json=data, headers=headers).json(),
                             {"buying": True, "selling": False})
            session_cookie = client.cookies.get("__Host-btc-session")
            self.assertEqual(client.post("/api/auth/logout", headers=headers, follow_redirects=False).status_code, 303)
            client.cookies.set("__Host-btc-session", session_cookie)
            self.assertEqual(client.get("/api/status").status_code, 401)
            self.assertEqual(self.login(client, subject="wrong-sub").headers["location"], ORIGIN + "/?signin=denied")

    def test_engine_controls_data_isolation_and_net_exit(self):
        owner = PaperLedger(self.engine, self.settings, lambda: self.now)
        other = PaperLedger(self.engine, self.settings, lambda: self.now, user_id=2)

        def tick(ledger, price):
            self.now += timedelta(seconds=5)
            mid = Decimal(price)
            ledger.tick(OrderBook(int(self.now.timestamp() * 1000),
                                  ((mid - 10, Decimal(1)),), ((mid + 10, Decimal(1)),)))

        tick(owner, "100000")
        tick(owner, "99300")
        tick(owner, "99500")
        self.assertEqual(owner.dashboard()["decision"]["buying"], "buying_stopped")
        owner.set_control("buying", True)
        tick(owner, "99510")
        self.assertEqual(len(owner.dashboard()["open_positions"]), 1)
        self.assertEqual(other.dashboard()["open_positions"], [])
        owner.set_control("buying", False)
        tick(owner, "102000")
        self.assertEqual(owner.dashboard()["decision"]["selling"], {"1": "selling_stopped"})
        owner.set_control("selling", True)
        tick(owner, "99600")
        self.assertEqual(len(owner.dashboard()["open_positions"]), 1)
        tick(owner, "102000")
        self.assertGreater(Decimal(owner.dashboard()["realized_profit_ngn"]), 0)
        self.assertEqual(other.dashboard()["realized_profit_ngn"], "0.00")
        self.assertEqual(other.dashboard()["trades"], [])

    def test_sell_target_updates_require_owner_csrf_and_open_position(self):
        with self.client() as client:
            with Session(self.engine) as session, session.begin():
                for user_id, slot, state in [(1, 1, "open"), (2, 1, "open"), (1, 2, "closed")]:
                    session.add(Position(user_id=user_id, slot=slot, state=state, budget_ngn=20000,
                                         target_price_ngn=Decimal("82215181.63")))
            url = "/api/positions/1/sell-target"
            self.assertEqual(client.put(url, json={"target_ngn": "88000000"}).status_code, 401)
            self.assertEqual(client.delete(url).status_code, 401)
            self.login(client)
            status = client.get("/api/status").json()
            self.assertEqual(len(status["open_positions"]), 1)
            self.assertEqual(client.put(url, json={"target_ngn": "88000000"}).status_code, 403)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": status["csrf_token"]}
            for invalid in (0, "0", "-1", "NaN", "Infinity", "1.001", "1000000000000"):
                self.assertEqual(client.put(url, json={"target_ngn": invalid}, headers=headers).status_code, 422)
            self.assertEqual(client.put("/api/positions/2/sell-target", json={"target_ngn": "1"},
                                        headers=headers).status_code, 404)
            self.assertEqual(client.delete("/api/positions/3/sell-target", headers=headers).status_code, 409)
            response = client.put(url, json={"target_ngn": "88000000"}, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["original_target_ngn"], "82215181.63")
            self.assertEqual(response.json()["effective_target_ngn"], "88000000.00")
            updated = client.get("/api/status").json()
            self.assertEqual(updated["open_positions"][0]["custom_target_ngn"], "88000000.00")
            self.assertEqual(updated["trades"], [])
            reset = client.delete(url, headers=headers)
            self.assertEqual(reset.status_code, 200)
            self.assertIsNone(reset.json()["custom_target_ngn"])
            self.assertEqual(reset.json()["effective_target_ngn"], "82215181.63")

    def test_capital_allocation_is_owner_only_and_independent_of_cash(self):
        with self.client() as client:
            url = "/api/capital-allocation"
            data = {"authorized_capital_ngn": "250000.03"}
            self.assertEqual(client.put(url, json=data).status_code, 401)
            self.login(client)
            status = client.get("/api/status").json()
            self.assertEqual(status["authorized_capital_ngn"], "100000.00")
            self.assertEqual(client.put(url, json=data).status_code, 403)
            headers = {"Origin": ORIGIN, "X-CSRF-Token": status["csrf_token"]}
            for value in ("5012.49", "NaN", "-10000", "250000.001", 250000, "1000000000000"):
                self.assertEqual(client.put(url, json={"authorized_capital_ngn": value}, headers=headers).status_code, 422)
            response = client.put(url, json=data, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["position_budget_ngn"], "50000.00")
            updated = client.get("/api/status").json()
            self.assertEqual(updated["authorized_capital_ngn"], "250000.03")
            self.assertEqual(updated["cash_ngn"], status["cash_ngn"])
            self.assertFalse(updated["controls"]["buying"])
