"""MD-04 batch/pagination contracts; all prices and identifiers are synthetic."""
from dataclasses import replace
from datetime import date
import json
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from capital_observatory.moex import (
    HttpTransport, MoexAdapter, MoexError, MoexHttpError, MoexNetworkError,
    history_url, parse_snapshot_batch, snapshot_batches,
)
from capital_observatory.request_queue import ProviderPolicy, RequestJob
from tests.test_moex import SHARE, BOND, NOW, payload
from tests.test_request_queue import FakeClock, queue


def batch_payload(listings, market="shares"):
    document = json.loads(payload(market).decode())
    for block in document.values():
        row = block["data"][0]
        block["data"] = []
        for listing in listings:
            copy = row[:]
            copy[block["columns"].index("SECID")] = listing.symbol
            copy[block["columns"].index("BOARDID")] = listing.board
            block["data"].append(copy)
    return json.dumps(document).encode()


FROM, TILL = date(2026, 11, 1), date(2026, 11, 28)


def history_page(start=0, total=2, days=(1,), size=1, market="shares"):
    listing = SHARE if market == "shares" else BOND
    columns = ["SECID", "BOARDID", "TRADEDATE", "CLOSE"]
    rows = [[listing.symbol, listing.board, f"2026-11-{d:02d}", 123] for d in days]
    if market == "shares":
        columns += ["TRADINGSESSION"]
        rows = [row + [3] for row in rows]
    return {"history": {"columns": columns, "data": rows},
            "history.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"], "data": [[start, total, size]]}}


def encoded(document):
    return json.dumps(document).encode()


def adapter(responses, *, policies=None):
    clock = FakeClock()
    q = queue(clock, policies or {"moex": ProviderPolicy(jitter=False), "other": ProviderPolicy(jitter=False)})
    transport = Mock()
    transport.get.side_effect = responses
    return MoexAdapter(transport, clock=clock.now, queue=q), transport, clock


class BatchTests(unittest.TestCase):
    def test_group_dedup_chunk_filter_and_no_hidden_board_choice(self):
        listings = [replace(SHARE, id=f"id-{i}", instrument_id=f"inst-{i}", symbol=f"S{i}") for i in range(21)]
        other = replace(SHARE, id="other", board="OTHER")
        targets = [(x, "shares") for x in listings] + [(listings[0], "shares"), (BOND, "bonds"), (other, "shares")]
        batches = snapshot_batches(targets)
        self.assertEqual([len(b.listings) for b in batches], [10, 10, 1, 1, 1])
        for batch in batches:
            url = urlsplit(batch.url)
            params = parse_qs(url.query)
            self.assertEqual(url.scheme, "http")
            self.assertEqual(params["securities"], [",".join(x.symbol for x in batch.listings)])
            self.assertEqual(params["iss.only"], ["securities,marketdata"])
            self.assertIn("BOARDID", params["securities.columns"][0])
            self.assertIn("/boards/" + batch.listings[0].board + "/", url.path)
        with self.assertRaises(MoexError):
            snapshot_batches([(SHARE, "shares"), (replace(SHARE, id="conflict"), "shares")])
        with self.assertRaises(MoexError):
            snapshot_batches([(SHARE, "shares"), (replace(SHARE, board="OTHER"), "shares")])

    def test_batch_parser_exact_values_and_reordered_columns(self):
        other = replace(SHARE, id="id-2", symbol="S2")
        batch = snapshot_batches([(SHARE, "shares"), (other, "shares")])[0]
        raw = batch_payload(batch.listings).replace(b'124.0', b'124.000000000000000001')
        # Verify exact precision directly from the MD-03 fixture as well.
        single = snapshot_batches([(SHARE, "shares")])[0]
        self.assertEqual(str(parse_snapshot_batch(payload(), single, retrieved_at=NOW)[0].latest[0].value),
                         "124.000000000000000001")
        document = json.loads(raw)
        for block in document.values():
            block["columns"].reverse()
            for row in block["data"]:
                row.reverse()
        result = parse_snapshot_batch(encoded(document), batch, retrieved_at=NOW)
        self.assertEqual([x.listing_id for x in result], [SHARE.id, other.id])

    def test_missing_extra_duplicate_or_wrong_board_rejects_entire_batch(self):
        other = replace(SHARE, id="id-2", symbol="S2")
        batch = snapshot_batches([(SHARE, "shares"), (other, "shares")])[0]
        for block in ("securities", "marketdata"):
            for change in (lambda b: b["data"].pop(),
                           lambda b: b["data"].append(b["data"][0]),
                           lambda b: b["data"][0].__setitem__(b["columns"].index("BOARDID"), "WRONG"),
                           lambda b: b["columns"].remove("LAST") if "LAST" in b["columns"] else b["columns"].remove("LOTSIZE")):
                document = json.loads(batch_payload(batch.listings))
                change(document[block])
                with self.subTest(block=block), self.assertRaises(MoexError):
                    parse_snapshot_batch(encoded(document), batch, retrieved_at=NOW)

    def test_adapter_batches_all_requests_use_same_limiter_and_timeout(self):
        targets = [(SHARE, "shares"), (BOND, "bonds"), (SHARE, "shares")]
        batches = snapshot_batches(targets)
        api, transport, clock = adapter([batch_payload(b.listings, b.market) for b in batches])
        results = api.snapshots(targets)
        self.assertEqual([x.listing_id for x in results], [SHARE.id, BOND.id])
        self.assertEqual(transport.get.call_count, 2)
        self.assertEqual(clock.seconds, 1)
        self.assertTrue(all(call.kwargs == {"timeout": 12} for call in transport.get.call_args_list))

    def test_moex_errors_classified_and_other_provider_runs_during_pause(self):
        api, transport, clock = adapter([MoexHttpError(429, "10"), payload()])
        jobs = api.snapshot_jobs([(SHARE, "shares")]) + (
            RequestJob("other", "synthetic", lambda timeout: clock.seconds),)
        results = api.queue.run(jobs)
        self.assertEqual(results[1].unwrap(), 0)
        self.assertEqual(results[0].unwrap()[0].listing_id, SHARE.id)
        self.assertEqual(clock.seconds, 10)
        self.assertEqual(transport.get.call_count, 2)

    def test_real_transport_network_error_is_retried_but_bad_json_is_not(self):
        opener = Mock()
        opener.open.side_effect = TimeoutError()
        api, _, clock = adapter([])
        api.transport = HttpTransport(opener=opener)
        with self.assertRaises(MoexNetworkError):
            api.snapshot(SHARE, "shares")
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(clock.seconds, 15)
        api, transport, _ = adapter([b"not JSON"])
        with self.assertRaises(MoexError):
            api.snapshot(SHARE, "shares")
        self.assertEqual(transport.get.call_count, 1)


class HistoryTests(unittest.TestCase):
    def test_explicit_bounded_history_url_and_session(self):
        url = urlsplit(history_url(SHARE, "shares", from_date=FROM, till_date=TILL, limit=5, start=10))
        query = parse_qs(url.query)
        self.assertEqual((url.scheme, url.netloc), ("http", "iss.moex.com"))
        self.assertEqual(query["start"], ["10"])
        self.assertEqual(query["limit"], ["5"])
        self.assertEqual(query["tradingsession"], ["3"])
        self.assertEqual(query["iss.only"], ["history,history.cursor"])
        self.assertEqual(query["history.cursor.columns"], ["INDEX,TOTAL,PAGESIZE"])
        for changes in ({"limit": 2}, {"start": -1}, {"session": True}, {"from_date": TILL, "till_date": FROM}):
            args = dict(from_date=FROM, till_date=TILL)
            args.update(changes)
            with self.assertRaises(MoexError):
                history_url(SHARE, "shares", **args)

    def test_two_pages_decimal_null_and_retrieval_time_without_finality(self):
        first, second = history_page(), history_page(start=1, days=(2,))
        second["history"]["data"][0][3] = None
        api, transport, clock = adapter([encoded(first).replace(b'123', b'123.000000000000000001'), encoded(second)])
        result = api.history(SHARE, "shares", from_date=FROM, till_date=TILL, limit=1)
        self.assertEqual((result.pages, len(result.rows)), (2, 2))
        self.assertEqual(str(result.rows[0].close), "123.000000000000000001")
        self.assertIsNone(result.rows[1].close)
        self.assertEqual(result.retrieved_at, clock.now())
        self.assertEqual(result.source_access_status, "unverified")
        self.assertEqual((result.rows[1].retrieved_at - result.rows[0].retrieved_at).total_seconds(), 1)
        self.assertEqual([parse_qs(urlsplit(c.args[0]).query)["start"] for c in transport.get.call_args_list], [["0"], ["1"]])

    def test_bonds_history_does_not_invent_session_support(self):
        page = history_page(total=1, market="bonds")
        api, transport, _ = adapter([encoded(page)])
        result = api.history(BOND, "bonds", from_date=FROM, till_date=TILL, limit=1)
        self.assertIsNone(result.rows[0].session)
        self.assertNotIn("tradingsession", transport.get.call_args.args[0])
        with self.assertRaises(MoexError):
            history_url(BOND, "bonds", from_date=FROM, till_date=TILL, session=1)

    def test_cursor_drift_gaps_duplicates_and_schema_fail_closed(self):
        def edit_row(page, column, value):
            page["history"]["data"][0][page["history"]["columns"].index(column)] = value
        mutations = [
            lambda p: p["history.cursor"]["data"][0].__setitem__(0, 0),
            lambda p: p["history.cursor"]["data"][0].__setitem__(1, 3),
            lambda p: p["history.cursor"]["data"][0].__setitem__(2, 0),
            lambda p: p["history.cursor"]["data"][0].__setitem__(1, True),
            lambda p: p["history"]["data"].clear(),
            lambda p: edit_row(p, "TRADEDATE", "2026-11-01"),
            lambda p: edit_row(p, "TRADEDATE", "2026-12-01"),
            lambda p: edit_row(p, "TRADEDATE", "2026-11-31"),
            lambda p: edit_row(p, "TRADINGSESSION", 1),
            lambda p: edit_row(p, "SECID", "UNEXPECTED"),
            lambda p: edit_row(p, "CLOSE", 0),
            lambda p: p.pop("history.cursor"),
        ]
        for mutate in mutations:
            second = history_page(start=1, days=(2,))
            mutate(second)
            api, transport, _ = adapter([encoded(history_page()), encoded(second)])
            with self.subTest(mutation=mutate), self.assertRaises(MoexError):
                api.history(SHARE, "shares", from_date=FROM, till_date=TILL, limit=1)
            self.assertEqual(transport.get.call_count, 2)

    def test_empty_short_page_and_limits_are_not_success(self):
        cases = [(history_page(total=0, days=()), {}),
                 (history_page(total=2, size=2), {}),
                 (history_page(), {"max_rows": 1}),
                 (history_page(), {"max_pages": 1})]
        for page, changes in cases:
            api, _, _ = adapter([encoded(page)])
            with self.subTest(changes=changes), self.assertRaises(MoexError):
                api.history(SHARE, "shares", from_date=FROM, till_date=TILL, **changes)

    def test_page_network_failure_returns_no_partial_download(self):
        api, transport, _ = adapter([encoded(history_page()), MoexHttpError(403)])
        with self.assertRaises(MoexHttpError):
            api.history(SHARE, "shares", from_date=FROM, till_date=TILL, limit=1)
        self.assertEqual(transport.get.call_count, 2)
        self.assertTrue(api.queue.state("moex").blocked)

    def test_future_history_row_and_naive_receipt_are_errors(self):
        page = history_page(total=1)
        page["history"]["data"][0][2] = "2026-12-01"
        api, _, _ = adapter([encoded(page)])
        with self.assertRaises(MoexError):
            api.history(SHARE, "shares", from_date=FROM, till_date=date(2026, 12, 1), limit=1)
        api, _, _ = adapter([encoded(history_page(total=1))])
        api.clock = lambda: NOW.replace(tzinfo=None)
        with self.assertRaises(ValueError):
            api.history(SHARE, "shares", from_date=FROM, till_date=TILL, limit=1)

    def test_history_page_retry_and_snapshot_share_pacing(self):
        api, transport, clock = adapter([MoexNetworkError("offline"), encoded(history_page(total=1)), payload()])
        api.history(SHARE, "shares", from_date=FROM, till_date=TILL, limit=1)
        api.snapshot(SHARE, "shares")
        self.assertEqual((transport.get.call_count, clock.seconds), (3, 6))
