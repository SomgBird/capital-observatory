"""Offline execution acceptance; synthetic adapters never installed in production."""
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from datetime import timedelta
import io
import json
import shutil
import sqlite3
import unittest
from unittest.mock import Mock, patch

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.market_data import MarketDataError
from capital_observatory.market_results import DownloadResult, MarketResults
from capital_observatory.migrations import SCHEMA_V6, V1_COLUMNS, V2_COLUMNS, V3_COLUMNS, V4_COLUMNS, V5_COLUMNS
from capital_observatory.moex import MoexError
from capital_observatory.refresh import (
    DownloadJob, MoexLatestDownloader, RefreshExecutor, RefreshSettings, scope_from_json,
)
from capital_observatory.request_queue import ProviderPolicy, ProviderHttpError, ProviderNetworkError, RequestJob
from capital_observatory.source_routing import SourcePolicy
from capital_observatory.sync import SyncError
from tests.test_market_data import create_v1
from tests import test_market_results as result_tests
from tests.test_moex_requests import batch_payload
from tests.test_source_routing import registry


class SyntheticDownloader:
    version = "test-v1"
    datasets = {"latest"}
    policy = ProviderPolicy(jitter=False)

    def __init__(self, code, case, action=None):
        self.code, self.case, self.action, self.calls = code, case, action, []

    def jobs(self, items, catalog, clock):
        for item in items:
            def load(timeout, item=item):
                self.calls.append((item.plan.request.target, clock()))
                if self.action:
                    self.action(item)
                return (DownloadResult(mapping=item.candidate.mapping, adapter_version=self.version,
                    checked_at=clock(), latest=(self.case.quote(listing_id=item.plan.request.target),),
                    failures=item.failures),)
            yield DownloadJob((item,), RequestJob(self.code, item.key, load))


class RefreshTests(unittest.TestCase):
    mapping = result_tests.MarketResultTests.mapping
    policy = result_tests.MarketResultTests.policy
    request = result_tests.MarketResultTests.request
    save = result_tests.MarketResultTests.save
    quote = result_tests.MarketResultTests.quote

    def setUp(self):
        result_tests.MarketResultTests.setUp(self)
        self.settings = RefreshSettings(self.catalog, registry(), clock=lambda: self.clock.now)
        self.a_loader = SyntheticDownloader("test-a", self)
        self.b_loader = SyntheticDownloader("test-b", self)
        self.set_scope((self.request(),))

    def set_scope(self, requests):
        return self.settings.apply_scope(self.settings.preview_scope(requests, base_version=self.settings.scope()[0]))

    def grant(self, source=None, **kwargs):
        return self.settings.record_access((source or self.a).id, "latest", enabled=True,
            evidence="Synthetic fixture permission for retrieval and storage", confirmed_by="test", **kwargs)

    def executor(self, catalog=None, loaders=None):
        return RefreshExecutor(catalog or self.catalog, registry(), clock=lambda: self.clock.now,
            downloaders=loaders if loaders is not None else (self.a_loader, self.b_loader),
            queue_options=dict(monotonic=lambda: self.clock.elapsed, sleep=self.clock.advance, jitter=lambda: 1))

    def test_unconfirmed_grant_expiry_and_revoke_are_fail_closed(self):
        self.assertEqual(self.executor().startup().status, "error")
        self.assertEqual(self.a_loader.calls, [])
        self.assertEqual(self.coordinator.status()["datasets"][0]["error_code"], "access_unconfirmed")
        self.clock.advance(60)
        self.grant(expires_at=self.clock.now + timedelta(seconds=60))
        self.assertEqual(self.executor().refresh().status, "success")
        old = self.market.latest()
        self.clock.advance(60)
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.market.latest(), old)
        self.grant()
        self.settings.record_access(self.a.id, "latest", enabled=False, evidence="Revoked", confirmed_by="test")
        self.clock.advance(60)
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(len(self.a_loader.calls), 1)
        self.assertEqual(len(self.settings.access_history()), 3)

    def test_startup_once_48_hours_restart_boundary_and_manual_reset(self):
        self.grant()
        executor = self.executor()
        self.assertEqual(executor.startup().status, "success")
        self.clock.advance(86399)
        self.assertEqual(self.executor().startup().disposition, "not_due")
        self.clock.advance(1)
        self.assertEqual(self.executor().startup().status, "success")
        self.clock.advance(172800)
        self.assertEqual(executor.startup().disposition, "startup_already_checked")
        self.assertEqual(len(self.a_loader.calls), 2)
        self.clock.advance(7 * 86400)
        with Catalog(self.path) as reopened:
            self.assertEqual(self.executor(reopened).startup().status, "success")
        self.assertEqual(len(self.a_loader.calls), 3)
        self.clock.advance(3600)
        self.assertEqual(executor.refresh().status, "success")
        self.assertEqual(self.executor().startup().disposition, "not_due")

    def test_failures_retry_limited_then_fallback_via_same_durable_queue(self):
        self.grant(); self.grant(self.b)
        self.a_loader.action = Mock(side_effect=ProviderNetworkError("offline"))
        result = self.executor().refresh()
        self.assertEqual(result.status, "success")
        self.assertEqual(len(self.a_loader.calls), 3)
        self.assertEqual(len(self.b_loader.calls), 1)
        selected = self.results.read(self.request())
        self.assertEqual(selected.actual_source_id, self.b.id)
        self.assertIn("temporary_unavailable", selected.fallback_reason)
        self.assertEqual({p["provider"]: p["requests"] for p in self.coordinator.status()["providers"]},
                         {"test-a": 3, "test-b": 1})

    def test_403_and_429_never_fallback_but_independent_source_runs(self):
        self.grant(); self.grant(self.b)
        self.save([self.mapping(s, listing) for s in (self.a, self.b) for listing in (self.lx, self.ly)],
            [SourcePolicy("listing", self.lx.id, "latest", (self.a.id, self.b.id), fallback_on="temporary_unavailable"),
             self.policy(self.b, "listing", self.ly.id)])
        self.set_scope((self.request(), self.request(self.ly)))
        for status in (429, 403):
            with self.subTest(status=status):
                self.a_loader.action = Mock(side_effect=ProviderHttpError(status, "100000"))
                result = self.executor().refresh()
                self.assertEqual(result.status, "partial")
                self.assertEqual(self.b_loader.calls[-1][0], self.ly.id)
                self.assertNotIn(self.lx.id, [i[0] for i in self.b_loader.calls])
                self.assertEqual(next(t for t in self.coordinator.run(result.run_id)["tasks"]
                                     if t["request"]["target"] == self.lx.id)["error_code"], f"http_{status}")
                count = len(self.a_loader.calls)
                self.clock.advance(60)
                with Catalog(self.path) as reopened:
                    self.assertEqual(self.executor(reopened).refresh().status, "partial")
                self.assertEqual(len(self.a_loader.calls), count)
                self.clock.advance(100000)

    def test_schema_and_validation_failure_preserve_previous_data_without_reserve(self):
        self.grant(); self.grant(self.b)
        self.executor().refresh()
        previous = self.market.latest()
        for action in (Mock(side_effect=MoexError("schema")), None):
            self.clock.advance(60)
            self.a_loader.action = action
            if action is None:
                with patch.object(self.results, "commit", side_effect=MarketDataError("bad units")):
                    executor = self.executor()
                    executor.results = self.results
                    self.assertEqual(executor.refresh().status, "error")
            else:
                self.assertEqual(self.executor().refresh().status, "error")
            self.assertEqual(self.market.latest(), previous)
            self.assertEqual(self.b_loader.calls, [])

    def test_revocation_during_request_and_before_retry_blocks_commit_and_fallback(self):
        self.grant(); self.grant(self.b)
        def revoke(item):
            self.settings.record_access(self.a.id, "latest", enabled=False, evidence="Revoked", confirmed_by="test")
        self.a_loader.action = revoke
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(self.market.latest(), ())
        self.grant(); self.clock.advance(60)
        def revoke_and_fail(item):
            revoke(item)
            raise ProviderNetworkError("offline")
        self.a_loader.action = revoke_and_fail
        self.assertEqual(self.executor().refresh().status, "error")
        self.assertEqual(len(self.a_loader.calls), 2)
        self.assertEqual(self.b_loader.calls, [])

    def test_scope_persists_deduplicates_and_keeps_unassigned_tasks(self):
        self.grant()
        preview = self.settings.preview_scope((self.request(), self.request(), self.request(self.ly)), base_version=1)
        self.assertEqual(len(preview.requests), 2)
        self.assertTrue(preview.warnings)
        self.settings.apply_scope(preview)
        with Catalog(self.path) as reopened:
            result = self.executor(reopened).refresh()
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(self.coordinator.run(result.run_id)["tasks"]), 2)
        self.assertEqual(len(self.a_loader.calls), 1)
        self.set_scope(())
        before = self.path.read_bytes()
        self.assertEqual(self.executor().startup().disposition, "scope_empty")
        self.assertEqual(before, self.path.read_bytes())

    def test_stale_scope_conflicting_units_and_strict_json(self):
        preview = self.settings.preview_scope((self.request(),), base_version=1)
        self.grant()
        with self.assertRaises(SyncError):
            self.settings.apply_scope(preview)
        with self.assertRaises(SyncError):
            self.settings.preview_scope((self.request(), replace(self.request(), unit="unknown")), base_version=1)
        for raw in ('{"base_version":0,"base_version":1,"requests":[]}', '{"base_version":1,"requests":[],"token":"x"}', '{}'):
            with self.assertRaises(SyncError):
                scope_from_json(raw)

    def test_unsupported_daily_is_visible_and_does_not_download_history(self):
        self.grant()
        self.settings.record_access(self.a.id, "daily", enabled=True, evidence="Synthetic", confirmed_by="test")
        self.set_scope((self.request(), self.request(dataset="daily")))
        result = self.executor().refresh()
        self.assertEqual(result.status, "partial")
        self.assertIn("executor_unsupported", [t["error_code"] for t in self.coordinator.run(result.run_id)["tasks"]])
        self.assertEqual(self.market.daily(), ())

    def test_existing_run_and_manual_interval_do_not_duplicate_io(self):
        self.grant()
        seen = []
        def reenter(item):
            with Catalog(self.path) as other:
                seen.append(self.executor(other).refresh())
        self.a_loader.action = reenter
        result = self.executor().refresh()
        self.assertEqual(seen[0].disposition, "existing")
        self.assertEqual(seen[0].run_id, result.run_id)
        self.assertEqual(self.executor().refresh().disposition, "manual_interval")
        self.assertEqual(len(self.a_loader.calls), 1)

    def test_database_failure_does_not_become_success_and_recovers_after_crash(self):
        self.grant()
        executor = self.executor()
        with patch.object(executor.results, "commit", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                executor.refresh()
        self.assertIsNone(self.coordinator.status()["last_success_at"])
        self.assertEqual(self.market.latest(), ())
        self.clock.advance(86400)
        self.assertEqual(self.executor().startup().status, "success")
        statuses = [r[0] for r in self.catalog.db.execute("SELECT status FROM sync_run")]
        self.assertEqual(statuses, ["interrupted", "success"])

    def test_moex_real_batch_adapter_to_writer_11_listings_two_requests(self):
        listings = [self.lx, self.ly]
        for i in range(9):
            instrument = self.catalog.add_instrument(f"Synthetic {i}", kind="equity")
            listings.append(self.catalog.add_listing(instrument.id, "MOEX", "TEST", f"S{i}", settlement_currency="RUB"))
        self.save([self.mapping(self.moex, i) for i in listings], [self.policy(self.moex)])
        self.set_scope(tuple(self.request(i) for i in listings))
        self.grant(self.moex)
        transport = Mock()
        def get(url, timeout):
            from urllib.parse import parse_qs, urlsplit
            symbols = parse_qs(urlsplit(url).query)["securities"][0].split(",")
            return batch_payload([i for symbol in symbols for i in listings if i.symbol == symbol])
        transport.get.side_effect = get
        outcome = self.executor(loaders=(MoexLatestDownloader(transport),)).refresh()
        self.assertEqual(outcome.status, "success")
        self.assertEqual(transport.get.call_count, 2)
        self.assertEqual(len({q.quote.listing_id for q in self.market.latest()}), 11)
        self.assertEqual(self.market.daily(), ())
        self.assertTrue(all(self.results.read(self.request(i)).actual_source_id == self.moex.id for i in listings))

    def test_scope_cli_is_read_only_and_never_grants_access(self):
        before = self.path.read_bytes()
        for command in ("refresh-scope", "source-access"):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--db", str(self.path), command]), 0)
            self.assertNotIn("token", output.getvalue())
        self.assertEqual(before, self.path.read_bytes())

    def test_paused_startup_does_not_retry_after_pause_expires_in_same_session(self):
        self.grant()
        self.a_loader.action = Mock(side_effect=ProviderHttpError(429, "200000"))
        self.executor().refresh()
        self.clock.advance(86400)
        executor = self.executor()
        self.assertEqual(executor.startup().disposition, "provider_paused")
        self.clock.advance(200000)
        self.a_loader.action = None
        self.assertEqual(executor.startup().disposition, "startup_already_checked")
        self.assertEqual(len(self.a_loader.calls), 1)
        self.assertEqual(self.executor().startup().status, "success")

    def test_configuration_change_during_request_does_not_change_frozen_writer(self):
        self.grant(); self.grant(self.b)
        def change(item):
            self.save([self.mapping(self.b)], [self.policy(self.b)])
            self.set_scope(())
        self.a_loader.action = change
        outcome = self.executor().refresh()
        self.assertEqual(outcome.status, "success")
        selected = self.results.read(self.request(), run_id=outcome.run_id)
        self.assertEqual(selected.actual_source_id, self.a.id)
        self.assertEqual(self.b_loader.calls, [])
        self.assertEqual(self.executor().refresh().disposition, "scope_empty")

    def test_scope_preview_apply_cli_and_unconfirmed_refresh(self):
        self.save([self.mapping(self.moex)], [self.policy(self.moex)])
        path = self.root / "scope.json"
        path.write_text(json.dumps({"base_version": 1, "requests": [asdict(self.request())]}), encoding="utf-8")
        before = self.path.read_bytes()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--db", str(self.path), "refresh-scope-preview", str(path)]), 0)
        self.assertEqual(before, self.path.read_bytes())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--db", str(self.path), "refresh-scope-apply", str(path), "--apply"]), 0)
            self.assertEqual(main(["--db", str(self.path), "refresh"]), 1)
        self.assertEqual(self.settings.scope()[0], 2)
        self.assertEqual(self.settings.access_history(), [])
        self.assertEqual(self.market.latest(), ())

    def test_v6_backup_race_rejects_without_partial_schema(self):
        path = self.root / "race.sqlite3"
        create_v1(path)
        with Catalog(path) as old:
            old.migrate(target_version=5)
            original_backup = old.backup
            def race():
                copied = original_backup()
                with Catalog(path) as other:
                    other.add_instrument("Concurrent")
                return copied
            with patch.object(old, "backup", side_effect=race), self.assertRaises(CatalogError):
                old.migrate()
            self.assertEqual(old.schema_version, 5)
            self.assertEqual([i.name for i in old.instruments()], ["Concurrent"])
            self.assertFalse(old.db.execute("SELECT 1 FROM sqlite_master WHERE name='refresh_scope_revision'").fetchone())

    def test_v6_migration_preserves_old_rows_rollback_backup_restore(self):
        path = self.root / "v5.sqlite3"
        create_v1(path)
        tables = (*V1_COLUMNS, *V2_COLUMNS, *V3_COLUMNS, *V4_COLUMNS, *V5_COLUMNS)
        with Catalog(path) as old:
            old.migrate(target_version=5)
            old.add_instrument("Preserved")
        before = path.read_bytes()
        with Catalog(path) as old:
            with self.assertRaises(SyncError):
                RefreshExecutor(old)
        self.assertEqual(before, path.read_bytes())
        with Catalog(path) as old:
            baseline = {t: [tuple(r) for r in old.db.execute(f'SELECT * FROM "{t}"')] for t in tables}
            with patch("capital_observatory.catalog.SCHEMA_V6", (*SCHEMA_V6, "INVALID DDL")):
                with self.assertRaises(sqlite3.Error):
                    old.migrate()
            self.assertEqual(old.schema_version, 5)
            self.assertFalse(old.db.execute("SELECT 1 FROM sqlite_master WHERE name='refresh_scope_revision'").fetchone())
            backup = old.migrate(target_version=6)
            self.assertEqual(old.schema_version, 6)
            self.assertIsNone(old.migrate(target_version=6))
            self.assertEqual(RefreshSettings(old).scope(), (0, ()))
            self.assertEqual(RefreshSettings(old).access_history(), [])
            for t in tables:
                actual = [tuple(r) for r in old.db.execute(f'SELECT * FROM "{t}"')]
                self.assertEqual([r for r in actual if r[0] < 6] if t == "schema_migration" else actual, baseline[t])
            self.assertEqual(old.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(old.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as old:
            self.assertEqual(old.schema_version, 5)
            for t in tables:
                self.assertEqual([tuple(r) for r in old.db.execute(f'SELECT * FROM "{t}"')], baseline[t])
