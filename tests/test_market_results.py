from contextlib import redirect_stdout
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.market_data import DailyValue, FxValue, MarketDataError, QuoteValue
from capital_observatory.market_results import DownloadResult, MarketResults
from capital_observatory.migrations import SCHEMA_V5, V1_COLUMNS, V2_COLUMNS, V3_COLUMNS, V4_COLUMNS
from capital_observatory.source_routing import RouteRequest, RoutingError, SourceMapping, SourcePolicy
from capital_observatory.sync import RefreshCoordinator, SyncError, task_key
from tests import test_source_routing as routing
from tests.test_market_data import create_v1
from tests.test_sync import Clock


class MarketResultTests(unittest.TestCase):
    mapping = routing.RoutingTests.mapping
    policy = routing.RoutingTests.policy
    request = routing.RoutingTests.request
    save = routing.RoutingTests.save

    def setUp(self):
        routing.RoutingTests.setUp(self)
        self.clock = Clock()
        self.coordinator = RefreshCoordinator(self.catalog, routing.registry(), clock=lambda: self.clock.now)
        self.results = MarketResults(self.catalog, coordinator=self.coordinator)
        self.save([self.mapping(s, dataset=d) for s in (self.a, self.b) for d in ("latest", "daily")],
                  [SourcePolicy("listing", self.lx.id, d, (self.a.id, self.b.id), fallback_on="temporary_unavailable")
                   for d in ("latest", "daily")])

    def quote(self, **kwargs):
        values = dict(listing_id=self.lx.id, field="price", value=Decimal("101.123456789012345678901"),
                      unit="currency_per_security", currency="RUB", market_date=self.clock.now.date(),
                      retrieved_at=self.clock.now, quality="verified")
        return QuoteValue(**{**values, **kwargs})

    def result(self, source=None, **kwargs):
        return DownloadResult(**{**dict(mapping=self.mapping(source), adapter_version="test-v1",
                               checked_at=self.clock.now, latest=(self.quote(),)), **kwargs})

    def start(self, request=None):
        return self.coordinator.acquire([request or self.request()], trigger="manual")

    def commit(self, result=None, request=None):
        request = request or self.request()
        run = self.start(request)
        self.results.commit(run.token, request, result or self.result())
        self.coordinator.finish(run.token)
        self.clock.advance(60)
        return run

    def test_exact_receipt_and_local_read_survive_restart_without_writes(self):
        run = self.commit()
        before = self.path.read_bytes()
        with Catalog(self.path) as other:
            selected = MarketResults(other, routing.registry()).read(self.request())
            self.assertEqual(selected.actual_source_id, self.a.id)
            self.assertEqual(selected.observations[0]["quote"]["value"], "101.123456789012345678901")
            self.assertEqual(selected.run_id, run.run_id)
            self.assertIsNone(selected.fallback_reason)
        self.assertEqual(before, self.path.read_bytes())

    def test_error_preserves_previous_fact_success_and_receipt(self):
        first = self.commit()
        old = self.market.latest()
        success = self.coordinator.status()["last_success_at"]
        second = self.start()
        self.results.reject(second.token, self.request(), "schema")
        self.assertEqual(self.coordinator.finish(second.token), "error")
        self.assertEqual(self.market.latest(), old)
        self.assertEqual(self.coordinator.status()["last_success_at"], success)
        selected = self.results.read(self.request())
        self.assertEqual(selected.run_id, first.run_id)
        self.assertEqual(selected.error_code, "schema")
        self.assertTrue(any("сохранённые" in x for x in selected.warnings))

    def test_null_and_omitted_fields_keep_dates_zero_is_not_missing(self):
        yesterday = self.clock.now.date() - timedelta(days=1)
        nkd = self.quote(field="accrued_interest", value=Decimal(0), market_date=yesterday)
        self.commit(self.result(latest=(self.quote(), nkd)))
        missing = self.quote(field="accrued_interest", value=None, quality="incomplete", missing_reason="provider null")
        self.clock.advance(86400)
        self.commit(self.result(latest=(self.quote(value=Decimal(102)), replace(missing, retrieved_at=self.clock.now))))
        selected = self.results.read(self.request())
        kept = next(q["quote"] for q in selected.observations if q["quote"]["field"] == "accrued_interest")
        self.assertEqual((kept["value"], kept["market_date"]), ("0", yesterday.isoformat()))
        self.assertTrue(any("Смешанные" in w for w in selected.warnings))
        self.assertTrue(any("прежние поля" in w for w in selected.warnings))

    def test_missing_first_price_remains_null_not_zero(self):
        self.commit(self.result(latest=(self.quote(value=None, quality="incomplete", missing_reason="no observation"),)))
        selected = self.results.read(self.request())
        self.assertIsNone(selected.observations[0]["quote"]["value"])
        self.assertTrue(selected.warnings)

    def test_unchanged_requires_prior_compatible_receipt_and_preserves_dates(self):
        first = self.commit()
        before = self.market.latest()
        self.clock.advance(86400)
        second = self.commit(self.result(latest=(), no_change_reason="Validated provider check: no new observations"))
        selected = self.results.read(self.request())
        self.assertEqual(selected.run_id, second.run_id)
        self.assertEqual(self.market.latest(), before)
        self.assertEqual(selected.observations, self.results.read(self.request(), run_id=first.run_id).observations)
        self.assertEqual(selected.last_status, "unchanged")

    def test_empty_and_false_unchanged_do_not_claim_success(self):
        run = self.start()
        for result in (self.result(latest=()), self.result(latest=(), no_change_reason="No new data")):
            with self.assertRaises(MarketDataError):
                self.results.commit(run.token, self.request(), result)
        self.assertEqual(self.market.latest(), ())
        self.assertEqual(self.coordinator.run(run.run_id)["tasks"][0]["status"], "pending")

    def test_validation_rejects_entire_dataset_and_can_record_explicit_failure(self):
        run = self.start()
        invalid = [self.result(mapping=replace(self.mapping(), external_id="OTHER")),
                   self.result(adapter_version="wrong"), self.result(checked_at=self.clock.now + timedelta(seconds=1)),
                   self.result(latest=(self.quote(value=1.1),)),
                   self.result(latest=(self.quote(value=Decimal("NaN")),)),
                   self.result(latest=(self.quote(currency="USD"),)),
                   self.result(latest=(self.quote(unit="percent_of_face", currency=None),)),
                   self.result(latest=(self.quote(listing_id=self.ly.id),)),
                   self.result(latest=(self.quote(market_date=self.clock.now.date() + timedelta(days=2)),)),
                   self.result(latest=(self.quote(retrieved_at=self.clock.now.replace(tzinfo=None)),)),
                   self.result(latest=(self.quote(), self.quote())),
                   self.result(latest=(self.quote(), self.quote(field="face_value", value=Decimal(0)))),
                   self.result(latest=(self.quote(field="lot_size", unit="securities_per_lot"),))]
        before = self.catalog._database_version()
        for value in invalid:
            with self.subTest(result=value):
                with self.assertRaises(MarketDataError):
                    self.results.commit(run.token, self.request(), value)
                self.assertEqual(self.catalog._database_version(), before)
        self.results.reject(run.token, self.request(), "invalid_result")
        self.assertEqual(self.coordinator.finish(run.token), "error")
        self.assertIsNone(self.coordinator.status()["last_success_at"])

    def test_allowed_fallback_is_explicit_separate_and_historical(self):
        first = self.commit()
        self.clock.advance(86400)
        second = self.commit(self.result(self.b, failures=("temporary_unavailable",), latest=(self.quote(value=Decimal(202)),)))
        self.assertEqual(len(self.market.latest()), 2)
        chosen = self.results.read(self.request())
        self.assertEqual((chosen.actual_source_id, chosen.fallback_reason), (self.b.id, "temporary_unavailable"))
        self.assertEqual(self.results.read(self.request(), run_id=first.run_id).actual_source_id, self.a.id)
        self.save([self.mapping(self.b)], [self.policy(self.b)])
        self.assertEqual(self.results.read(self.request()).actual_source_id, self.b.id)
        historical = self.results.read(self.request(), run_id=second.run_id)
        self.assertEqual(historical.configuration_version, 1)
        self.assertEqual(historical.fallback_reason, "temporary_unavailable")

    def test_forbidden_fallback_missing_and_persistent_403_429(self):
        run = self.start()
        for reason in ("403", "429", "schema", "mapping", "licence", "missing"):
            with self.subTest(reason=reason), self.assertRaises(RoutingError):
                self.results.commit(run.token, self.request(), self.result(self.b, failures=(reason,)))
        self.assertEqual(self.results.read(self.request()).observations, ())
        for blocked, http in ((1, 403), (0, 429)):
            with self.catalog.transaction():
                self.catalog.db.execute("INSERT OR REPLACE INTO sync_provider_state VALUES (?,?,?,?,?,?,?,?)",
                    ("test-a", (self.clock.now + timedelta(hours=1)).isoformat(), None, blocked, 0, 1, http, self.clock.now.isoformat()))
            with self.assertRaises(MarketDataError):
                self.results.commit(run.token, self.request(), self.result(self.b, failures=("temporary_unavailable",)))
        self.assertEqual(self.market.latest(), ())

    def test_frozen_plan_not_new_configuration_controls_writer(self):
        run = self.start()
        self.save([self.mapping(self.b)], [self.policy(self.b)])
        with self.assertRaises(SyncError):
            self.results.commit(run.token, self.request(), self.result(self.b))
        self.results.commit(run.token, self.request(), self.result())
        self.coordinator.finish(run.token)
        self.assertEqual(self.results.read(self.request()).observations, ())
        self.assertEqual(self.results.read(self.request(), version=1).actual_source_id, self.a.id)

    def test_receipt_and_observations_rollback_on_database_failure_and_lost_lease(self):
        run = self.start()
        self.catalog.db.execute("CREATE TEMP TRIGGER fail_receipt BEFORE INSERT ON market_result BEGIN SELECT RAISE(ABORT,'disk'); END")
        with self.assertRaises(sqlite3.Error):
            self.results.commit(run.token, self.request(), self.result())
        self.assertEqual(self.market.latest(), ())
        self.assertEqual(self.coordinator.run(run.run_id)["tasks"][0]["status"], "pending")
        self.catalog.db.execute("DROP TRIGGER fail_receipt")
        save = self.results.store._save
        def expire(*args, **kwargs):
            changed = save(*args, **kwargs)
            self.clock.advance(121)
            return changed
        with patch.object(self.results.store, "_save", side_effect=expire), self.assertRaises(SyncError):
            self.results.commit(run.token, self.request(), self.result())
        self.assertEqual(self.market.latest(), ())
        self.assertEqual(self.catalog.db.execute("SELECT COUNT(*) FROM market_result").fetchone()[0], 0)

    def test_correction_history_and_receipt_are_not_overwritten(self):
        first = self.commit()
        run = self.start()
        corrected = self.result(latest=(self.quote(value=Decimal(99)),))
        with self.assertRaises(MarketDataError):
            self.results.commit(run.token, self.request(), corrected)
        self.results.commit(run.token, self.request(), replace(corrected, correction_reason="Provider correction"))
        self.coordinator.finish(run.token)
        self.assertEqual(self.results.read(self.request()).observations[0]["quote"]["value"], "99")
        self.assertEqual(self.results.read(self.request(), run_id=first.run_id).observations[0]["quote"]["value"], "101.123456789012345678901")
        self.assertEqual(self.catalog.db.execute("SELECT COUNT(*) FROM market_quote_correction").fetchone()[0], 1)

    def test_daily_finality_idempotency_and_explicit_revisions(self):
        request = self.request(dataset="daily")
        daily = DailyValue(self.quote(), self.clock.now.date(), "confirmed")
        result = self.result(mapping=self.mapping(dataset="daily"), latest=(), daily=(daily,))
        self.commit(result, request)
        self.commit(replace(result, checked_at=self.clock.now), request)
        self.assertEqual(len(self.market.daily(history=True)), 1)
        self.commit(replace(result, checked_at=self.clock.now, daily=(replace(daily, finality="preliminary"),)), request)
        self.assertEqual(self.market.daily()[0].finality, "confirmed")
        revised = replace(daily, quote=replace(daily.quote, value=Decimal(103), retrieved_at=self.clock.now))
        self.commit(replace(result, checked_at=self.clock.now, daily=(revised,), correction_reason="close corrected"), request)
        self.assertEqual(len(self.market.daily(history=True)), 2)
        self.assertEqual(self.results.read(request).observations[0]["revision"], 2)

    def test_daily_reader_combines_ranges_without_mixing_sources(self):
        request = self.request(dataset="daily")
        first = DailyValue(self.quote(), self.clock.now.date(), "confirmed")
        self.commit(self.result(mapping=self.mapping(dataset="daily"), latest=(), daily=(first,)), request)
        self.clock.advance(86400)
        second = DailyValue(self.quote(), self.clock.now.date(), "confirmed")
        run = self.commit(self.result(mapping=self.mapping(dataset="daily"), latest=(), daily=(second,)), request)
        self.assertEqual(len(self.results.read(request).observations), 2)
        self.assertEqual(len(self.results.read(request, run_id=run.run_id).observations), 1)
        self.commit(self.result(mapping=self.mapping(self.b, dataset="daily"), latest=(), daily=(second,),
                                failures=("temporary_unavailable",)), request)
        selection = self.results.read(request)
        self.assertEqual(len(selection.observations), 1)
        self.assertEqual(selection.actual_source_id, self.b.id)

    def test_partial_cycle_persists_valid_dataset_only(self):
        requests = (self.request(), self.request(dataset="daily"))
        run = self.coordinator.acquire(requests)
        self.results.commit(run.token, requests[0], self.result())
        self.results.reject(run.token, requests[1], "pagination")
        self.assertEqual(self.coordinator.finish(run.token), "partial")
        self.assertEqual(len(self.market.latest()), 1)
        self.assertEqual(self.market.daily(), ())
        self.assertIsNone(self.coordinator.status()["last_success_at"])

    def test_moex_parser_to_result_preserves_incomplete_last_and_units(self):
        from capital_observatory.moex import parse_snapshot
        mapping = replace(self.mapping(self.moex), board="TQBR", external_id="TESTSHARE")
        # Match the synthetic ISS fixture's explicit listing identity.
        listing = self.catalog.add_listing(self.x.id, "MOEX", "TQBR", "TESTSHARE", settlement_currency="RUB")
        mapping = replace(mapping, target=listing.id)
        self.save([mapping], [SourcePolicy("listing", listing.id, "latest", (self.moex.id,))])
        payload = (Path(__file__).parent / "fixtures/moex_shares.json").read_bytes()
        document = json.loads(payload)
        for block in ("securities", "marketdata"):
            cols = document[block]["columns"]
            for row in document[block]["data"]:
                row[cols.index("SECID")] = listing.symbol
                row[cols.index("BOARDID")] = listing.board
        snapshot = parse_snapshot(json.dumps(document).encode(), listing, "shares", retrieved_at=self.clock.now)
        request = self.request(listing)
        self.commit(DownloadResult(mapping=mapping, adapter_version="md04-v1", checked_at=self.clock.now,
                                   latest=snapshot.latest), request)
        selected = self.results.read(request)
        self.assertEqual(selected.actual_source_id, self.moex.id)
        self.assertTrue(selected.warnings)
        self.assertEqual(self.market.daily(), ())

    def test_v5_backup_race_rejects_without_partial_ddl(self):
        path = self.root / "race.sqlite3"
        create_v1(path)
        with Catalog(path) as old:
            old.migrate(target_version=4)
            backup = old.backup
            def race():
                copied = backup()
                with Catalog(path) as other:
                    other.add_instrument("Concurrent")
                return copied
            with patch.object(old, "backup", side_effect=race), self.assertRaises(CatalogError):
                old.migrate()
            self.assertEqual(old.schema_version, 4)
            self.assertEqual([i.name for i in old.instruments()], ["Concurrent"])
            self.assertFalse(old.db.execute("SELECT 1 FROM sqlite_master WHERE name='market_result'").fetchone())

    def test_fx_exact_pair_and_revision(self):
        request = RouteRequest("fx", "USD/RUB", "fx", "quote_per_base", "RUB", "official_rate")
        mapping = SourceMapping(self.a.id, "fx", "fx", "USD/RUB", "usd-rub", unit="quote_per_base", currency="RUB", semantics="official_rate")
        self.save([mapping], [SourcePolicy("fx", "USD/RUB", "fx", (self.a.id,))])
        fx = FxValue("USD", "RUB", self.clock.now.date(), Decimal("90.1234567890123456789"), self.clock.now, "verified")
        self.commit(self.result(mapping=mapping, latest=(), fx=(fx,)), request)
        self.assertEqual(self.results.read(request).observations[0]["fx"]["rate"], str(fx.rate))
        run = self.start(request)
        with self.assertRaises(MarketDataError):
            self.results.commit(run.token, request, self.result(mapping=mapping, latest=(), fx=(replace(fx, base_currency="EUR"),)))
        self.assertEqual(len(self.market.fx_rates(history=True)), 1)

    def test_cli_and_history_are_read_only_and_do_not_expose_token(self):
        run = self.commit()
        before = self.path.read_bytes()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--db", str(self.path), "market-resolve", "--scope", "listing", "--target", self.lx.id,
                "--dataset", "latest", "--unit", "currency_per_security", "--currency", "RUB", "--semantics", "snapshot", "--run", run.run_id]), 0)
        self.assertEqual(json.loads(output.getvalue())["actual_source_id"], self.a.id)
        self.assertNotIn(run.token, output.getvalue())
        self.assertNotIn(run.token, str(self.results.history()))
        self.assertEqual(self.path.read_bytes(), before)

    def test_stale_warning_latest_correction_and_exclusive_history_options(self):
        first = self.commit()
        self.clock.advance(86400)
        self.assertTrue(any("24 часов" in w for w in self.results.read(self.request()).warnings))
        for value in (Decimal(201), Decimal(202)):
            run = self.coordinator.acquire([self.request()], trigger="backfill")
            self.results.commit(run.token, self.request(), self.result(latest=(self.quote(value=value),),
                                                                      correction_reason="Explicit correction"))
            self.coordinator.finish(run.token)
            self.clock.advance(60)
        self.assertEqual(self.results.read(self.request()).observations[0]["quote"]["value"], "202")
        with self.assertRaises(MarketDataError):
            self.results.read(self.request(), run_id=first.run_id, version=1)

    def test_v5_migration_backup_restore_rollback_and_no_hidden_upgrade(self):
        path = self.root / "v4.sqlite3"
        create_v1(path)
        with Catalog(path) as old:
            old.migrate(target_version=4)
            old.add_instrument("Preserved")
        before = path.read_bytes()
        with Catalog(path) as old:
            with self.assertRaises(MarketDataError):
                MarketResults(old)
        self.assertEqual(before, path.read_bytes())
        tables = (*V1_COLUMNS, *V2_COLUMNS, *V3_COLUMNS, *V4_COLUMNS)
        with Catalog(path) as old:
            baseline = {t: list(old.db.execute(f'SELECT * FROM "{t}"')) for t in tables}
            with patch("capital_observatory.catalog.SCHEMA_V5", (*SCHEMA_V5, "INVALID DDL")):
                with self.assertRaises(sqlite3.Error):
                    old.migrate(target_version=5)
            self.assertEqual(old.schema_version, 4)
            backup = old.migrate(target_version=5)
            self.assertEqual(old.schema_version, 5)
            self.assertIsNone(old.migrate(target_version=5))
            self.assertEqual(old.db.execute("SELECT COUNT(*) FROM market_result").fetchone()[0], 0)
            for table in tables:
                actual = list(old.db.execute(f'SELECT * FROM "{table}"'))
                if table == "schema_migration":
                    actual = [r for r in actual if r[0] < 5]
                self.assertEqual(actual, baseline[table])
            restored = self.root / "restored-v4.sqlite3"
            shutil.copyfile(backup, restored)
            with Catalog(restored) as prior:
                self.assertEqual(prior.schema_version, 4)
                for table in tables:
                    self.assertEqual(list(prior.db.execute(f'SELECT * FROM "{table}"')), baseline[table])
            self.assertEqual(old.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(old.db.execute("PRAGMA foreign_key_check").fetchall(), [])
