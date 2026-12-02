"""MD-03 contracts: wholly synthetic ISS data; no external API access."""
from dataclasses import replace
from datetime import date, datetime, UTC
from decimal import Decimal
from email.message import Message
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import Request
from urllib.parse import parse_qs, urlsplit

from capital_observatory.catalog import Catalog, TradingListing
from capital_observatory.market_data import MarketStore, MarketDataError
from capital_observatory.__main__ import main
from capital_observatory.moex import (
    BASE_URL, MAX_BYTES, HttpTransport, MoexAdapter, MoexError, MoexHttpError,
    _NoRedirect, parse_snapshot, snapshot_url,
)


FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
SHARE = TradingListing("listing-share", "instrument-share", "MOEX", "TEST", "TESTSHARE")
BOND = TradingListing("listing-bond", "instrument-bond", "MOEX", "TESTB", "TESTBOND")


def payload(market="shares"):
    return (FIXTURES / f"moex_{market}.json").read_bytes()


def altered(block, operation, market="shares"):
    data = json.loads(payload(market))
    operation(data[block])
    return json.dumps(data).encode()


def change_column(block, name, value):
    block["data"][0][block["columns"].index(name)] = value


def parse(data=None, listing=SHARE, market="shares"):
    return parse_snapshot(payload(market) if data is None else data, listing, market, retrieved_at=NOW)


class MoexContractTests(unittest.TestCase):
    def test_exact_decimal_columns_and_identity_without_invented_date(self):
        snapshot = parse()
        price, lot = snapshot.latest
        self.assertEqual(price.value, Decimal("124.000000000000000001"))
        self.assertEqual((price.listing_id, price.currency, price.unit),
                         (SHARE.id, "RUB", "currency_per_security"))
        self.assertIsNone(price.observed_at)
        self.assertIsNone(price.market_date)
        self.assertEqual(price.quality, "incomplete")
        self.assertEqual(lot.value, 10)
        self.assertEqual(snapshot.origins[0].column, "LAST")
        self.assertEqual((snapshot.transport, snapshot.source_access_status), ("http", "unverified"))
        self.assertIn("2026-11-27", price.raw_market_time)
        self.assertTrue(snapshot.warnings)

    def test_reordered_columns_and_unknown_addition_are_supported(self):
        def reorder(block):
            change_column(block, "LAST", 124)
            block["columns"].reverse()
            for row in block["data"]:
                row.reverse()
        self.assertEqual(parse(altered("marketdata", reorder)).latest[0].value,
                         Decimal("124"))

    def test_fallback_preserves_own_day_and_bond_units_currencies_zero_negative(self):
        snapshot = parse(listing=BOND, market="bonds")
        values = {q.field: q for q in snapshot.latest}
        self.assertEqual(values["price"].value, Decimal("98.125"))
        self.assertEqual(values["price"].market_date, date(2026, 11, 27))
        self.assertEqual(values["price"].quality, "verified")
        self.assertEqual(values["price"].unit, "percent_of_face")
        self.assertIsNone(values["price"].currency)
        self.assertEqual(values["face_value"].currency, "USD")
        self.assertEqual(values["accrued_interest"].currency, "RUB")
        self.assertEqual(values["accrued_interest"].value, 0)
        self.assertIsNone(values["accrued_interest"].market_date)
        self.assertEqual(values["yield_pct"].value, Decimal("-0.125"))
        self.assertEqual(snapshot.origins[0].column, "PREVPRICE")

    def test_null_is_missing_and_missing_currency_is_unknown(self):
        data = altered("securities", lambda b: change_column(b, "ACCRUEDINT", None), "bonds")
        snapshot = parse(data, BOND, "bonds")
        accrued = snapshot.latest[3]
        self.assertIsNone(accrued.value)
        self.assertTrue(accrued.missing_reason)
        data = altered("securities", lambda b: change_column(b, "CURRENCYID", None))
        self.assertEqual(parse(data).latest[0].unit, "unknown")

    def test_invalid_shapes_empty_blocks_wrong_identity_and_duplicates_fail(self):
        mutations = [
            lambda b: b.pop("data"), lambda b: b.update(data=[]),
            lambda b: b["data"][0].pop(),
            lambda b: b["columns"].append(b["columns"][0]),
            lambda b: b["columns"].__setitem__(b["columns"].index("SECID"), "RENAMED"),
            lambda b: b["data"].append(b["data"][0]),
            lambda b: change_column(b, "BOARDID", "OTHER"),
            lambda b: change_column(b, "SECID", "OTHER"),
        ]
        for mutation in mutations:
            for block in ("securities", "marketdata"):
                with self.subTest(block=block, mutation=mutation), self.assertRaises(MoexError):
                    parse(altered(block, mutation))
        for data in (b"{}", b"[]", b"<html>error</html>", b"\xff", b'{"x":1,"x":2}',
                     b'{"x":NaN}', b'{"x":Infinity}', b"[" * 1100, b"x" * (MAX_BYTES + 1)):
            with self.subTest(data=data[:30]), self.assertRaises(MoexError):
                parse(data)

    def test_invalid_values_do_not_silently_fallback(self):
        for value in (0, -1, True, "124.5", "NaN", [], {}):
            with self.subTest(value=value), self.assertRaises(MoexError):
                parse(altered("marketdata", lambda b: change_column(b, "LAST", value)))
        for name, value in (("LOTSIZE", 1.5), ("FACEVALUE", 0), ("CURRENCYID", "unknown")):
            with self.subTest(name=name), self.assertRaises(MoexError):
                parse(altered("securities", lambda b: change_column(b, name, value), "bonds"), BOND, "bonds")

    def test_bad_previous_date_or_naive_receipt_fail(self):
        for value in ("bad", "2026-11-31", "2030-01-01", "20261127", "2026-W48-5", 10):
            with self.subTest(value=value), self.assertRaises(MoexError):
                parse(altered("securities", lambda b: change_column(b, "PREVDATE", value), "bonds"), BOND, "bonds")
        with self.assertRaises(MarketDataError):
            parse_snapshot(payload(), SHARE, "shares", retrieved_at=NOW.replace(tzinfo=None))
        data = altered("securities", lambda b: change_column(b, "PREVDATE", "2026-11-30"), "bonds")
        at_midnight = NOW.replace(hour=23)  # Already November 30 in Moscow.
        snapshot = parse_snapshot(data, BOND, "bonds", retrieved_at=at_midnight)
        self.assertEqual(snapshot.latest[0].market_date, date(2026, 11, 30))

    def test_route_uses_explicit_market_board_and_symbol_without_guessing(self):
        url = urlsplit(snapshot_url(SHARE, "shares"))
        self.assertEqual(url.path, "/iss/engines/stock/markets/shares/boards/TEST/securities/TESTSHARE.json")
        query = parse_qs(url.query)
        self.assertEqual(query["iss.only"], ["securities,marketdata"])
        self.assertIn("SECID", query["securities.columns"][0].split(","))
        self.assertIn("LAST", query["marketdata.columns"][0].split(","))
        for listing in (replace(SHARE, board=None), replace(SHARE, venue="OTHER"),
                        replace(SHARE, symbol="a/b"), replace(SHARE, board="")):
            with self.assertRaises(MoexError):
                snapshot_url(listing, "shares")
        with self.assertRaises(MoexError):
            snapshot_url(SHARE, "unknown")

    def test_injected_transport_and_clock_one_request_no_database(self):
        transport = Mock()
        transport.get.return_value = payload()
        result = MoexAdapter(transport, clock=lambda: NOW).snapshot(SHARE, "shares")
        transport.get.assert_called_once_with(snapshot_url(SHARE, "shares"), timeout=12)
        self.assertEqual(result.latest[0].retrieved_at, NOW)

    def test_storage_roundtrip_and_null_preserves_previous_accrued(self):
        with tempfile.TemporaryDirectory() as tmp, Catalog(Path(tmp) / "market.sqlite3", create=True) as catalog:
            instrument = catalog.add_instrument("Synthetic bond")
            listing = catalog.add_listing(instrument.id, "MOEX", BOND.board, BOND.symbol)
            store = MarketStore(catalog)
            source = store.add_source("moex-test", "Synthetic MOEX", kind="provider", access_status="unverified")
            first = parse(listing=listing, market="bonds")
            store.save(source.id, latest=first.latest)
            second = parse(altered("securities", lambda b: change_column(b, "ACCRUEDINT", None), "bonds"), listing, "bonds")
            store.save(source.id, latest=second.latest)
            accrued = next(q.quote for q in store.latest() if q.quote.field == "accrued_interest")
            self.assertEqual(accrued.value, 0)
            self.assertEqual(len(store.daily()), 0)
            self.assertEqual(catalog.schema_version, 7)


    def test_cli_preview_is_read_only_and_reports_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.sqlite3"
            with Catalog(path, create=True) as catalog:
                instrument = catalog.add_instrument("Synthetic share")
                listing = catalog.add_listing(instrument.id, "MOEX", SHARE.board, SHARE.symbol)
            original = path.read_bytes()
            args = ["--db", str(path), "moex-preview", str(FIXTURES / "moex_shares.json"),
                    "--listing", listing.id, "--market", "shares", "--retrieved-at", NOW.isoformat()]
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(args), 0)
            decoded = json.loads(output.getvalue())
            self.assertEqual(decoded["latest"][0]["value"], "124.000000000000000001")
            self.assertEqual(decoded["source_access_status"], "unverified")
            self.assertEqual(path.read_bytes(), original)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(main(args[:-1] + ["2026-11-29T12:00:00"]), 1)
                bad = list(args)
                bad[5] = "unknown-listing"
                self.assertEqual(main(bad), 1)
            self.assertEqual(path.read_bytes(), original)


class Response(io.BytesIO):
    def __init__(self, data=b"{}", status=200, content_type="application/json; charset=utf-8", url=None):
        super().__init__(data)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.url = url or snapshot_url(SHARE, "shares")

    def geturl(self):
        return self.url


class HttpTransportTests(unittest.TestCase):
    def test_http_request_headers_timeout_and_bytes(self):
        opener = Mock()
        opener.open.return_value = Response(payload())
        self.assertEqual(HttpTransport(opener=opener).get(snapshot_url(SHARE, "shares")), payload())
        request = opener.open.call_args.args[0]
        self.assertEqual(request.type, "http")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 12)

    def test_no_tls_other_hosts_credentials_or_redirects(self):
        opener = Mock()
        transport = HttpTransport(opener=opener)
        for url in ("https://iss.moex.com/iss/a", "http://user:secret@iss.moex.com/iss/a",
                    "http://iss.moex.com.evil/iss/a", "http://iss.moex.com:80/iss/a",
                    "http://iss.moex.com/other", "http://iss.moex.com/iss/../other"):
            with self.subTest(url=url), self.assertRaises(MoexError):
                transport.get(url)
        opener.open.assert_not_called()
        for newurl in ("https://iss.moex.com/iss/a", "http://iss.moex.com/iss/a", "http://other/iss/a"):
            with self.assertRaises(MoexError):
                _NoRedirect().redirect_request(Request(BASE_URL), None, 302, "", {}, newurl)

    def test_http_errors_expose_retry_after_and_never_retry(self):
        for status in (403, 429, 500):
            headers = Message()
            headers["Retry-After"] = "120"
            opener = Mock()
            opener.open.side_effect = HTTPError(BASE_URL, status, "failure", headers, None)
            with self.subTest(status=status), self.assertRaises(MoexHttpError) as caught:
                HttpTransport(opener=opener).get(snapshot_url(SHARE, "shares"))
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(caught.exception.retry_after, "120")
            self.assertEqual(opener.open.call_count, 1)

    def test_timeout_invalid_response_and_oversize_are_errors(self):
        for error in (URLError("offline"), TimeoutError()):
            opener = Mock()
            opener.open.side_effect = error
            with self.assertRaises(MoexError):
                HttpTransport(opener=opener).get(snapshot_url(SHARE, "shares"))
        for response in (Response(status=500), Response(content_type="text/html"),
                         Response(url="https://iss.moex.com/iss/"), Response(b"x" * (MAX_BYTES + 1))):
            opener = Mock()
            opener.open.return_value = response
            with self.assertRaises(MoexError):
                HttpTransport(opener=opener).get(snapshot_url(SHARE, "shares"))
        for value in (0, -1, float("nan"), 61, True):
            with self.assertRaises(MoexError):
                HttpTransport(timeout=value)
