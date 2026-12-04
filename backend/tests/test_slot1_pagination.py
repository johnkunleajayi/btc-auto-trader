import json
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest import TestCase
from unittest.mock import MagicMock, patch

from app.slot1_incident import ORDER_SCAN_STATES, Blocked, diagnose_exchange_history, diagnose_history_page, history, review_exchange


def response(rows, headers):
    fixture = MagicMock()
    fixture.status = 200
    fixture.__enter__.return_value = fixture
    fixture.read.return_value = json.dumps({"status": "success", "message": "Success", "data": rows}).encode()
    fixture.headers = Message()
    for name, value in headers.items():
        fixture.headers[name] = value
    return fixture


class QuidaxPaginationTests(TestCase):
    @patch("app.slot1_incident.build_opener")
    def test_verified_empty_order_history(self, opener):
        for current in ({}, {"X-Page": ""}, {"X-Page": "0"}, {"X-Page": "1"}):
            with self.subTest(current=current):
                opener.return_value.open.return_value.__enter__.return_value = response(
                    [], {"X-Total-Pages": "0", "X-Next-Page": "", **current},
                )
                filters = {"market": "btcngn", "state": "wait", "order_by": "desc"}
                self.assertEqual(list(history("test-only", "/users/me/orders", filters)), [])
                request = opener.return_value.open.call_args.args[0]
                url = urlsplit(request.full_url)
                self.assertEqual(request.get_method(), "GET")
                self.assertTrue(url.path.endswith("/users/me/orders"))
                self.assertEqual(parse_qs(url.query),
                                 {key: [value] for key, value in {**filters, "page": "1", "per_page": "100"}.items()})

    @patch("app.slot1_incident.fetch_balances")
    @patch("app.slot1_incident.build_opener")
    def test_production_empty_wait_page_allows_completed_orders_trades_and_balances(self, opener, balances):
        # Production returned HTTP 200, a success envelope, and no pagination metadata.
        empty_orders = response([], {})
        empty_orders.read.return_value = b'{"status":"success","data":[]}'
        completed = response([{"id": "filled-order", "market": "btcngn",
                               "created_at": "2026-12-04T01:13:00Z"}],
                             {"X-Page": "1", "X-Total-Pages": "1"})
        trades = response([{"id": "fill", "market": "btcngn", "created_at": "2026-12-04T01:13:01Z"}],
                          {"X-Page": "1", "X-Total-Pages": "1"})
        opener.return_value.open.return_value.__enter__.side_effect = [
            completed if state == "done" else empty_orders for state in ORDER_SCAN_STATES
        ] + [trades]
        balances.return_value = {"ngn_available": "1000", "ngn_locked": "0",
                                 "btc_available": "0.001", "btc_locked": "0"}

        result = review_exchange("test-only")
        self.assertEqual(result["states"]["wait"], 0)
        self.assertEqual(result["possible_orders"], 1)
        self.assertEqual(result["possible_fills"], 1)
        self.assertTrue(result["wallets_stable"])
        self.assertEqual(balances.call_count, 2)
        requests = [call.args[0] for call in opener.return_value.open.call_args_list]
        self.assertEqual([parse_qs(urlsplit(req.full_url).query).get("state") for req in requests],
                         [[state] for state in ORDER_SCAN_STATES] + [None])
        self.assertTrue(urlsplit(requests[-1].full_url).path.endswith("/users/me/trades"))
        self.assertTrue(all(req.get_method() == "GET" for req in requests))

    @patch("app.slot1_incident.build_opener")
    def test_empty_order_exception_rejects_metadata_wrong_status_and_later_pages(self, opener):
        first_page = response([{"id": "order"}],
                              {"X-Page": "1", "X-Next-Page": "2", "X-Total-Pages": "2"})
        empty = response([], {})
        contradictory_body = response([], {})
        contradictory_body.read.return_value = b'{"status":"success","data":[],"meta":{"next_page":2}}'
        wrong_status = response([], {})
        wrong_status.status = 201
        for pages in (
            [response([], {"X-Next-Page": "2"})], [contradictory_body], [wrong_status], [first_page, empty],
        ):
            with self.subTest(pages=len(pages)):
                opener.return_value.open.return_value.__enter__.side_effect = pages
                with self.assertRaisesRegex(Blocked, "missing or invalid X-Total-Pages"):
                    list(history("test-only", "/users/me/orders", {"state": "wait"}))

    @patch("app.slot1_incident.build_opener")
    def test_trade_history_follows_verified_pages(self, opener):
        opener.return_value.open.return_value.__enter__.side_effect = [
            response([{"id": "trade-1"}], {"X-Page": "1", "X-Total-Pages": "2", "X-Next-Page": "2"}),
            response([{"id": "trade-2"}], {"X-Page": "2", "X-Total-Pages": "2", "X-Next-Page": ""}),
        ]
        self.assertEqual(list(history("test-only", "/users/me/trades", {})),
                         [{"id": "trade-1"}, {"id": "trade-2"}])
        requests = opener.return_value.open.call_args_list
        self.assertEqual([parse_qs(urlsplit(call.args[0].full_url).query)["page"] for call in requests],
                         [["1"], ["2"]])

    @patch("app.slot1_incident.build_opener")
    def test_empty_or_numbered_history_with_unverified_metadata_fails_closed(self, opener):
        for rows, headers, reason in (
            ([], {}, "missing or invalid X-Total-Pages"),
            ([], {"X-Total-Pages": "1"}, "X-Page missing or blank"),
            ([], {"X-Page": "1", "X-Total-Pages": "2", "X-Next-Page": "2"}, "empty or out-of-range"),
            ([], {"X-Total-Pages": "0", "X-Next-Page": "2"}, "inconsistent zero-page"),
            ([{"id": "trade-1"}], {"X-Total-Pages": "0"}, "inconsistent zero-page"),
            ([{"id": "trade-1"}], {"X-Page": "2", "X-Total-Pages": "2"}, "X-Page does not match"),
            ([{"id": "trade-1"}], {"X-Page": "1", "X-Total-Pages": "2"}, "inconsistent X-Next-Page"),
        ):
            with self.subTest(reason=reason):
                opener.return_value.open.return_value.__enter__.return_value = response(rows, headers)
                with self.assertRaisesRegex(Blocked, f"trade history, requested page 1: {reason}"):
                    list(history("test-only", "/users/me/trades", {}))

    @patch("app.slot1_incident.build_opener")
    def test_reported_wait_failure_and_diagnostic_with_missing_total_header(self, opener):
        fixture = response([], {"X-Page": "1", "X-Next-Page": "", "Link": "private-url",
                                "Authorization": "private-token", "X-Account-Id": "private-account"})
        fixture.status = 200
        fixture.read.return_value = json.dumps({
            "status": "success", "data": [{"id": "private-order"}],
            "meta": {"total_pages": 1, "next_page": None, "owner": "private-account"},
            "private-key": "private-value",
        }).encode()
        opener.return_value.open.return_value.__enter__.return_value = fixture

        with self.assertRaisesRegex(Blocked, r"Quidax order history \(wait\), requested page 1: missing or invalid X-Total-Pages"):
            list(history("private-key", "/users/me/orders",
                         {"market": "btcngn", "state": "wait", "order_by": "desc"}))
        evidence = diagnose_history_page("private-key", "/users/me/orders",
                                         {"market": "btcngn", "state": "wait", "order_by": "desc"}, 1)
        self.assertEqual(evidence["upstream_http_status"], 200)
        self.assertEqual(evidence["query"], {"market": "btcngn", "state": "wait", "order_by": "desc",
                                             "page": 1, "per_page": 100})
        self.assertEqual(evidence["pagination_headers"], {"x-page": [1], "x-next-page": ["blank"],
                                                           "link": ["redacted"]})
        self.assertEqual(evidence["json_structure"]["data_item_count"], 1)
        self.assertEqual(evidence["json_structure"]["pagination"]["meta"], {"total_pages": 1, "next_page": None})
        self.assertNotIn("private-", json.dumps(evidence))


    @patch("app.slot1_incident.fetch_balances")
    @patch("app.slot1_incident.build_opener")
    def test_diagnostic_collects_all_sources_even_on_provider_and_transport_errors(self, opener, balances):
        balances.side_effect = [
            {"ngn_available": "76543.21", "ngn_locked": "0", "btc_available": "0", "btc_locked": "0"},
            {"ngn_available": "76542.21", "ngn_locked": "0", "btc_available": "0", "btc_locked": "0"},
        ]

        def upstream(request, timeout):
            parts = urlsplit(request.full_url)
            query = parse_qs(parts.query)
            state = query.get("state", ["trades"])[0]
            page = query["page"][0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(timeout, 4)
            if state == "done" and page == "1":
                fixture = response([{"id": "private-order"}], {})
                fixture.read.return_value = b'{"status":"success","data":[{"id":"private-order"}],"meta":{"total_pages":2}}'
                return fixture
            if state == "cancel":
                headers = Message()
                headers["X-Page"] = "1"
                raise HTTPError(request.full_url, 429, "private-error", headers,
                                BytesIO(b'{"status":"error","message":"private-error"}'))
            if state == "expired":
                raise TimeoutError("private-timeout")
            if state == "trades" and page == "1":
                return response([{"id": "private-fill"}],
                                {"X-Page": "1", "X-Next-Page": "2", "X-Total-Pages": "2"})
            if state == "trades":
                return response([{"id": "private-fill-2"}],
                                {"X-Page": "2", "X-Next-Page": "", "X-Total-Pages": "2"})
            if state == "pending_cancel":
                fixture = response([], {})
                fixture.read.return_value = b"<html>private-error</html>"
                return fixture
            return response([], {})

        opener.return_value.open.side_effect = upstream
        result = diagnose_exchange_history("private-key")
        orders = result["order_history"]
        self.assertEqual(set(orders), set(ORDER_SCAN_STATES))
        self.assertEqual(opener.return_value.open.call_count, len(ORDER_SCAN_STATES) + 3)
        self.assertEqual(orders["wait"][0]["json_structure"]["data_item_count"], 0)
        self.assertEqual(orders["done"][0]["json_structure"]["pagination"]["meta"], {"total_pages": 2})
        self.assertEqual([page["query"]["page"] for page in orders["done"]], [1, 2])
        self.assertEqual(orders["cancel"][0]["upstream_http_status"], 429)
        self.assertEqual(orders["expired"][0]["transport_error"], "upstream response unavailable")
        self.assertEqual(orders["pending_cancel"][0]["json_structure"]["format"], "invalid_json")
        self.assertEqual([page["query"]["page"] for page in result["trade_history"]], [1, 2])
        self.assertEqual(result["wallet_checks"], {"before": "ok", "after": "ok",
                                                   "stable": False, "unlocked_after": True})
        serialized = json.dumps(result)
        self.assertNotIn("private-", serialized)
        self.assertNotIn("76543.21", serialized)
