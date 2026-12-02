"""MD-07: synthetic calendar, HTTP and permission decisions; no real data/network."""
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta, UTC
from decimal import Decimal
import io
import json
import shutil
import sqlite3
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.history import HistorySettings, calendar_from_json
from capital_observatory.market_data import MarketDataError, MarketStore
from capital_observatory.market_results import MarketResults
from capital_observatory.migrations import SCHEMA_V7
from capital_observatory.refresh import MoexLatestDownloader, RefreshExecutor, RefreshSettings
from capital_observatory.request_queue import ProviderHttpError, ProviderNetworkError
from capital_observatory.sync import RefreshCoordinator
from tests import test_source_routing as routing
from tests.test_market_data import create_v1
from tests.test_sync import Clock


class HistoryTests(unittest.TestCase):
    mapping = routing.RoutingTests.mapping
    policy = routing.RoutingTests.policy
    request = routing.RoutingTests.request
    save = routing.RoutingTests.save

    def setUp(self):
        routing.RoutingTests.setUp(self)
        self.clock = Clock()
        self.settings = RefreshSettings(self.catalog, clock=lambda: self.clock.now)
        self.history = HistorySettings(self.catalog, clock=lambda: self.clock.now)
        self.daily_request = self.request(dataset="daily")
        self.save([self.mapping(self.moex, dataset="daily")], [self.policy(self.moex, dataset="daily")])
        self.settings.apply_scope(self.settings.preview_scope((self.daily_request,), base_version=0))
        self.settings.record_access(self.moex.id, "daily", enabled=True,
            evidence="Synthetic test permission", confirmed_by="test")
        self.configure()
        self.calls, self.page_size, self.price = [], 100, "123.123456789012345678901"
        self.transport = Mock()
        self.transport.get.side_effect = self.response

    def configure(self, *, first=date(2026, 11, 25), end=date(2026, 12, 31), closed=(), final_hour=0):
        days = [first + timedelta(days=i) for i in range((end - first).days + 1)]
        self.entry = dict(listing_id=self.lx.id, market="shares", board=self.lx.board,
            start_date=first.isoformat(), calendar_from=first.isoformat(), calendar_till=end.isoformat(),
            evidence="SYNTHETIC calendar, not MOEX facts", confirmed_by="test",
            sessions=[dict(date=d.isoformat(), final_after=datetime.combine(d, datetime.min.time(), UTC)
                          .replace(hour=final_hour).isoformat()) for d in days if d not in closed])
        self.history.apply(self.history.preview(dict(base_version=self.history.configuration()["base_version"],
                                                     entries=[self.entry])))

    def response(self, url, *, timeout):
        self.calls.append((url, timeout))
        params = parse_qs(urlsplit(url).query)
        lo, hi, start = params["from"][0], params["till"][0], int(params["start"][0])
        dates = [s["date"] for s in self.entry["sessions"] if lo <= s["date"] <= hi]
        rows = [[self.lx.symbol, self.lx.board, d, self.price, 3] for d in dates[start:start+self.page_size]]
        payload = json.dumps({"history": {"columns": ["SECID", "BOARDID", "TRADEDATE", "CLOSE", "TRADINGSESSION"],
            "data": rows}, "history.cursor": {"columns": ["INDEX", "TOTAL", "PAGESIZE"],
                                              "data": [[start, len(dates), self.page_size]]}})
        return (payload.replace(json.dumps(self.price), self.price) if self.price is not None else payload).encode()

    def executor(self, catalog=None):
        return RefreshExecutor(catalog or self.catalog, clock=lambda: self.clock.now,
            downloaders=(MoexLatestDownloader(self.transport),), queue_options={
                "monotonic": lambda: self.clock.elapsed, "sleep": self.clock.advance, "jitter": lambda: 1})

    def run_backfill(self, first, last, **kwargs):
        return self.executor().backfill(self.daily_request, first, last, **kwargs)

    def test_daily_pages_decimal_restart_and_seven_day_gap_one_cycle(self):
        self.page_size = 3
        first = self.executor().startup()
        self.assertEqual(first.status, "success")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(self.market.daily()), 8)
        self.assertEqual(self.market.daily()[0].quote.value, Decimal(self.price))
        self.assertEqual(self.history.ranges()[-1]["confirmed_through"], "2026-12-02")
        self.assertEqual(self.market.latest(), ())
        self.clock.advance(7 * 86400)
        self.calls.clear()
        with Catalog(self.path) as catalog:
            executor = self.executor(catalog)
            self.assertEqual(executor.startup().status, "success")
            self.assertEqual(executor.startup().disposition, "startup_already_checked")
        self.assertEqual(parse_qs(urlsplit(self.calls[0][0]).query)["from"], ["2026-11-27"])
        self.assertEqual(len(self.market.daily()), 15)
        self.assertEqual(self.catalog.db.execute("SELECT COUNT(*) FROM sync_run").fetchone()[0], 2)

    def test_backfill_chunks_resume_and_do_not_move_global_dates(self):
        self.configure(first=date(2026, 10, 1))
        first, last = date(2026, 10, 1), date(2026, 11, 15)
        initial = RefreshCoordinator(self.catalog).status()
        self.assertEqual(self.run_backfill(first, last).status, "success")
        self.assertEqual(self.history.ranges()[-1]["till_date"], "2026-10-31")
        self.clock.advance(60)
        with Catalog(self.path) as catalog:
            self.assertEqual(self.executor(catalog).backfill(self.daily_request, first, last).status, "success")
        self.assertEqual(self.history.ranges()[-1]["from_date"], "2026-11-01")
        self.assertEqual(len(self.market.daily()), 46)
        self.clock.advance(60)
        self.run_backfill(first, last)
        self.assertEqual(len(self.market.daily()), 46)
        after = RefreshCoordinator(self.catalog).status()
        for field in ("last_attempt_at", "last_success_at", "next_auto_due_at", "last_status"):
            self.assertEqual(after[field], initial[field])

    def test_late_page_error_rolls_back_range_and_retry_starts_uncommitted_range(self):
        self.page_size = 3
        def fail(url, **kwargs):
            if parse_qs(urlsplit(url).query)["start"] != ["0"]:
                raise ProviderNetworkError("synthetic")
            return self.response(url, **kwargs)
        self.transport.get.side_effect = fail
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.market.daily(), ())
        self.assertEqual(self.history.ranges(), [])
        self.transport.get.side_effect = self.response
        self.clock.advance(60)
        self.calls.clear()
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(parse_qs(urlsplit(self.calls[0][0]).query)["start"], ["0"])

    def test_bad_cursor_duplicate_session_and_missing_date_never_commit(self):
        for defect in ("cursor", "duplicate", "session", "missing", "outside", "empty"):
            with self.subTest(defect=defect):
                def bad(url, **kwargs):
                    doc = json.loads(self.response(url, **kwargs))
                    rows = doc["history"]["data"]
                    if defect == "cursor": doc["history.cursor"]["data"][0][0] = 1
                    elif defect == "duplicate": rows[1][2] = rows[0][2]
                    elif defect == "session": rows[0][4] = 1
                    elif defect == "outside": rows[0][2] = "2026-11-01"
                    elif defect == "empty":
                        rows.clear(); doc["history.cursor"]["data"][0][1] = 0
                    else:
                        rows.pop(); doc["history.cursor"]["data"][0][1] -= 1
                    return json.dumps(doc).encode()
                self.transport.get.side_effect = bad
                self.assertEqual(self.executor().refresh().status, "error")
                self.assertEqual(self.market.daily(), ())
                self.assertEqual(self.history.ranges(), [])
                self.clock.advance(60)

    def test_closed_date_empty_check_keeps_old_market_date(self):
        closed = date(2026, 12, 2)
        self.configure(closed=(closed,))
        self.run_backfill(date(2026, 12, 1), date(2026, 12, 1))
        previous = self.market.daily()
        self.clock.advance(60)
        self.assertEqual(self.run_backfill(closed, closed).status, "success")
        self.assertEqual(self.market.daily(), previous)
        self.assertEqual(self.history.ranges()[-1]["confirmed_through"], closed.isoformat())
        selected = MarketResults(self.catalog).read(self.daily_request)
        self.assertEqual(len(selected.observations), 1)
        self.assertIn("без торговых", " ".join(selected.warnings))

    def test_preliminary_promotes_and_null_does_not_advance_checkpoint(self):
        self.configure(final_hour=20)
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(self.market.daily()[-1].finality, "preliminary")
        self.assertEqual(self.history.ranges()[-1]["confirmed_through"], "2026-12-01")
        self.clock.advance(10 * 3600)
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(self.market.daily()[-1].finality, "confirmed")
        self.assertEqual(self.market.daily()[-1].revision, 2)
        self.clock.advance(60)
        self.price = None
        prior = self.market.daily()
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(self.market.daily(), prior)
        self.assertIsNone(self.history.ranges()[-1]["confirmed_through"])

    def test_revision_keeps_historical_result_and_read_is_offline(self):
        first = self.executor().refresh()
        results = MarketResults(self.catalog)
        old = results.read(self.daily_request, run_id=first.run_id)
        self.price = "125"
        self.clock.advance(60)
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(results.read(self.daily_request, run_id=first.run_id), old)
        self.assertEqual(self.market.daily()[-1].revision, 2)
        before = self.path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "history-status"]), 0)
        self.assertIn("confirmed_through", output.getvalue())
        self.assertNotIn('"token"', output.getvalue())
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_calendar_expired_coverage_and_access_do_not_get(self):
        self.history.apply(self.history.preview({"base_version": 1, "entries": []}))
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.calls, [])
        self.configure(end=date(2026, 12, 1))
        self.clock.advance(60)
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.calls, [])
        self.configure()
        self.clock.advance(60)
        self.settings.record_access(self.moex.id, "daily", enabled=False, evidence="Synthetic revoke", confirmed_by="test")
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.calls, [])

    def test_calendar_and_mapping_are_frozen_during_pagination(self):
        self.page_size = 3
        def change(url, **kwargs):
            response = self.response(url, **kwargs)
            if len(self.calls) == 1:
                self.history.apply(self.history.preview({"base_version": 1, "entries": []}))
                self.save([self.mapping(self.moex, dataset="daily")],
                          [replace(self.policy(self.moex, dataset="daily"), enabled=False)])
            return response
        self.transport.get.side_effect = change
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(self.history.ranges()[-1]["calendar_version"], 1)
        self.assertEqual(json.loads(self.history.ranges()[-1]["mapping_json"])["external_id"], self.lx.symbol)

    def test_revocation_between_pages_and_http_403_429_preserve_data(self):
        self.page_size = 3
        def revoke(url, **kwargs):
            payload = self.response(url, **kwargs)
            self.settings.record_access(self.moex.id, "daily", enabled=False, evidence="test", confirmed_by="test")
            return payload
        self.transport.get.side_effect = revoke
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.market.daily(), ())
        self.settings.record_access(self.moex.id, "daily", enabled=True, evidence="test", confirmed_by="test")
        self.clock.advance(60)
        self.transport.get.side_effect = ProviderHttpError(429, "600")
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.history.ranges(), [])
        self.clock.advance(600)
        self.transport.get.side_effect = ProviderHttpError(403)
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertTrue(RefreshCoordinator(self.catalog).status()["providers"][0]["blocked"])

    def test_checkpoint_failure_rolls_back_quotes_receipt_and_task(self):
        self.catalog.db.execute("CREATE TRIGGER fail_checkpoint BEFORE INSERT ON history_range "
                                "BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        self.catalog.db.commit()
        with self.assertRaises(sqlite3.Error):
            self.executor().refresh()
        self.assertEqual(self.market.daily(), ())
        self.assertEqual(self.history.ranges(), [])
        self.assertEqual(self.catalog.db.execute("SELECT COUNT(*) FROM market_result").fetchone()[0], 0)
        self.assertEqual(self.catalog.db.execute("SELECT status FROM sync_task").fetchone()[0], "pending")

    def test_writer_independently_rejects_forged_finality_or_range(self):
        self.configure(final_hour=20)
        for defect in ("finality", "range"):
            with self.subTest(defect=defect):
                executor = self.executor()
                original = executor.results.commit
                def forged(token, request, result):
                    if defect == "finality":
                        result = replace(result, daily=tuple(replace(q, finality="confirmed") for q in result.daily))
                    else:
                        result = replace(result, history_range={**result.history_range, "till_date": "2026-12-01"})
                    return original(token, request, result)
                with patch.object(executor.results, "commit", side_effect=forged):
                    self.assertEqual(executor.refresh().status, "error")
                self.assertEqual(self.market.daily(), ())
                self.assertEqual(self.history.ranges(), [])
                self.clock.advance(60)

    def test_calendar_preview_stale_strict_json_and_bounds(self):
        before = self.path.read_bytes()
        preview = self.history.preview({"base_version": 1, "entries": [self.entry]})
        self.assertEqual(before, self.path.read_bytes())
        self.catalog.add_instrument("Concurrent")
        with self.assertRaises(MarketDataError): self.history.apply(preview)
        for payload in (b'{"base_version":1,"base_version":2,"entries":[]}', b'[]', b'{'):
            with self.assertRaises(MarketDataError): calendar_from_json(payload)
        for first, last in ((date(2026, 12, 3), date(2026, 12, 2)),
                            (date(2026, 12, 1), date(2026, 12, 3))):
            with self.assertRaises(MarketDataError): self.run_backfill(first, last)
        self.assertEqual(self.calls, [])

    def test_cli_calendar_preview_apply_backup_and_backfill(self):
        path = self.root / "calendar.json"
        path.write_text(json.dumps({"base_version": 1, "entries": [self.entry]}), encoding="utf-8")
        before = self.path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "history-calendar-preview", str(path)]), 0)
        self.assertEqual(before, self.path.read_bytes())
        self.assertIn("configuration_json", output.getvalue())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "history-calendar-apply", str(path), "--apply"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["saved_version"], 2)
        with Catalog(result["backup"]) as restored:
            self.assertEqual(HistorySettings(restored, clock=lambda: self.clock.now).configuration()["base_version"], 1)
        executor = self.executor()
        with patch("capital_observatory.refresh.RefreshExecutor", return_value=executor), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "history-backfill", "--listing", self.lx.id,
                "--from", "2026-11-25", "--till", "2026-12-02", "--unit", "currency_per_security", "--currency", "RUB"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["ranges"][0]["confirmed_through"], "2026-12-02")
        self.assertNotIn('"token"', output.getvalue())

    def test_calendar_extension_reuses_compatible_checkpoint_but_revision_invalidates_it(self):
        self.configure(first=date(2026, 10, 1))
        self.executor().refresh()
        self.configure(first=date(2026, 10, 1), end=date(2027, 1, 1))
        plan = self.router.resolve(self.daily_request)
        prepared = self.history.prepare(plan, self.clock.now)
        self.assertEqual(prepared["from_date"], "2026-11-26")
        self.entry["sessions"][0]["final_after"] = "2026-10-01T01:00:00+00:00"
        self.history.apply(self.history.preview({"base_version": 3, "entries": [self.entry]}))
        self.assertEqual(self.history.prepare(plan, self.clock.now)["from_date"], "2026-10-01")

    def test_bond_history_uses_percent_and_no_share_session_filter(self):
        bond = self.catalog.add_instrument("Synthetic bond", kind="bond")
        listing = self.catalog.add_listing(bond.id, "MOEX", "TESTB", "BOND", settlement_currency="RUB")
        mapping = replace(self.mapping(self.moex, listing, "daily"), market="bonds", unit="percent_of_face", currency="")
        from capital_observatory.source_routing import SourcePolicy
        self.save([mapping], [SourcePolicy("listing", listing.id, "daily", (self.moex.id,))])
        request = replace(self.daily_request, target=listing.id, unit="percent_of_face", currency="")
        self.settings.apply_scope(self.settings.preview_scope((request,), base_version=1))
        self.history.apply(self.history.preview({"base_version": 1, "entries": [
            {**self.entry, "listing_id": listing.id, "board": listing.board, "market": "bonds"}]}))
        def response(url, **kwargs):
            self.assertNotIn("tradingsession", parse_qs(urlsplit(url).query))
            document = json.loads(self.response(url, **kwargs))
            document["history"]["columns"].pop()
            for row in document["history"]["data"]:
                row[0], row[1], row[3] = listing.symbol, listing.board, 93
                row.pop()
            return json.dumps(document).encode()
        self.transport.get.side_effect = response
        self.assertEqual(self.executor().refresh().status, "success")
        self.assertEqual(self.market.daily()[0].quote.unit, "percent_of_face")
        self.assertIsNone(self.market.daily()[0].quote.currency)
        self.assertEqual(self.market.daily()[0].quote.value, Decimal(93))

    def test_v6_to_v7_no_silent_upgrade_rollback_restore_and_race(self):
        path = self.root / "v6.sqlite3"
        create_v1(path)
        with Catalog(path) as old:
            old.migrate(target_version=6)
            old.add_instrument("Preserved")
        before = path.read_bytes()
        with Catalog(path) as old:
            with self.assertRaises(MarketDataError): HistorySettings(old, clock=lambda: self.clock.now)
        self.assertEqual(path.read_bytes(), before)
        with Catalog(path) as old:
            baseline = "\n".join(old.db.iterdump())
            with patch("capital_observatory.catalog.SCHEMA_V7", (*SCHEMA_V7, "BAD DDL")):
                with self.assertRaises(sqlite3.Error): old.migrate(target_version=7)
            self.assertEqual("\n".join(old.db.iterdump()), baseline)
            backup = old.migrate(target_version=7)
            self.assertEqual(old.schema_version, 7)
            self.assertIsNone(old.migrate(target_version=7))
            self.assertEqual(old.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(old.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(HistorySettings(old, clock=lambda: self.clock.now).configuration()["entries"], [])
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as old:
            self.assertEqual("\n".join(old.db.iterdump()), baseline)
            original = old.backup
            def race():
                result = original()
                with Catalog(restored) as other: other.add_instrument("Race")
                return result
            with patch.object(old, "backup", side_effect=race):
                with self.assertRaises(CatalogError): old.migrate(target_version=7)
            self.assertEqual(old.schema_version, 6)
