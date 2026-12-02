"""MD-08 synthetic diagnostics/editor acceptance, network denied by check.py."""
from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
import os
import shutil
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.data_status import DataStatus
from capital_observatory.data_ui import DataStatusPanel, SourceEditor
from capital_observatory.market_results import DownloadResult, MarketResults
from capital_observatory.market_data import DailyValue
from capital_observatory.request_queue import ProviderHttpError, ProviderNetworkError
from capital_observatory.source_routing import SourcePolicy
from tests import test_refresh as refresh_tests
from tests.test_source_routing import registry


class DataStatusTests(unittest.TestCase):
    mapping = refresh_tests.RefreshTests.mapping
    policy = refresh_tests.RefreshTests.policy
    request = refresh_tests.RefreshTests.request
    save = refresh_tests.RefreshTests.save
    quote = refresh_tests.RefreshTests.quote
    set_scope = refresh_tests.RefreshTests.set_scope
    grant = refresh_tests.RefreshTests.grant
    executor = refresh_tests.RefreshTests.executor

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        refresh_tests.RefreshTests.setUp(self)
        self.status = DataStatus(self.catalog, registry(), clock=lambda: self.clock.now)

    def latest_row(self, snapshot=None):
        return next(r for r in (snapshot or self.status.read())["datasets"]
                    if r["request"] == self.request().__dict__)

    def editor(self):
        editor = SourceEditor(self.catalog, registry=registry())
        self.addCleanup(editor.close)
        return editor

    def test_empty_unknown_and_cli_read_do_not_write_or_expose_token(self):
        with Catalog(self.root / "empty.sqlite3", create=True) as empty:
            before = empty.path.read_bytes()
            snapshot = DataStatus(empty).read()
            self.assertEqual((snapshot["scope_count"], snapshot["datasets"]), (0, []))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--db", str(empty.path), "data-status"]), 0)
            self.assertNotIn("token", json.loads(output.getvalue())["state"])
            self.assertEqual(before, empty.path.read_bytes())
        before = self.path.read_bytes()
        row = self.latest_row()
        self.assertEqual(row["freshness"], "missing")
        self.assertIsNone(row["actual_source_id"])
        self.assertFalse(any(a["confirmed"] for a in row["access"]))
        self.assertEqual(before, self.path.read_bytes())

    def test_error_stale_and_reopen_preserve_success_and_market_date(self):
        self.grant()
        self.executor().refresh()
        first = self.latest_row()
        self.clock.advance(2 * 86400)
        self.a_loader.action = lambda _: (_ for _ in ()).throw(ProviderHttpError(403))
        self.executor().refresh()
        before = self.path.read_bytes()
        with Catalog(self.path) as reopened:
            snapshot = DataStatus(reopened, registry(), clock=lambda: self.clock.now).read()
        row = self.latest_row(snapshot)
        self.assertEqual(row["last_success_at"], first["last_success_at"])
        self.assertEqual(row["observation_dates"], first["observation_dates"])
        self.assertEqual((row["last_status"], row["freshness"], row["error_code"]), ("error", "stale_check", "http_403"))
        self.assertTrue(any("Старая дата цены" in warning for warning in row["warnings"]))
        self.assertTrue(next(p for p in snapshot["providers"] if p["source_id"] == self.a.id)["blocked"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertNotIn("token", json.dumps(snapshot))

    def test_fallback_partial_and_provider_pause_remain_distinct(self):
        self.grant(); self.grant(self.b)
        self.a_loader.action = lambda _: (_ for _ in ()).throw(ProviderNetworkError("synthetic"))
        self.executor().refresh()
        row = self.latest_row()
        self.assertEqual((row["selected_source_id"], row["actual_source_id"], row["fallback_reason"]),
                         (self.a.id, self.b.id, "temporary_unavailable"))
        self.clock.advance(86400)
        self.save([self.mapping(s, listing) for s in (self.a, self.b) for listing in (self.lx, self.ly)],
                  [SourcePolicy("listing", self.lx.id, "latest", (self.a.id, self.b.id), fallback_on="temporary_unavailable"),
                   self.policy(self.b, "listing", self.ly.id)])
        self.set_scope((self.request(), self.request(self.ly)))
        self.a_loader.action = lambda _: (_ for _ in ()).throw(ProviderHttpError(429, "100000"))
        self.executor().refresh()
        snapshot = self.status.read()
        self.assertEqual(snapshot["state"]["last_status"], "partial")
        a = next(p for p in snapshot["providers"] if p["source_id"] == self.a.id)
        self.assertTrue(a["paused"])
        self.assertGreaterEqual(a["requests_total"], 4)
        self.assertEqual(self.latest_row(snapshot)["actual_source_id"], self.b.id)
        self.assertEqual(self.latest_row(snapshot)["error_code"], "http_429")

    def test_policy_switch_retains_history_but_does_not_misattribute_old_value(self):
        self.grant()
        self.executor().refresh()
        previous = self.market.latest()
        editor = self.editor()
        editor.config = replace(editor.config, policies=(self.policy(self.b, "listing", self.lx.id),))
        editor.validate_draft()
        self.assertTrue(editor.apply_button.isEnabled())
        editor.apply_draft()
        row = self.latest_row()
        self.assertEqual(row["selected_source_id"], self.b.id)
        self.assertIsNone(row["actual_source_id"])
        self.assertEqual(self.market.latest(), previous)
        self.assertTrue(MarketResults(self.catalog, registry()).history())

    def test_forms_override_disable_restore_inheritance_and_daily_separation(self):
        self.save([self.mapping(s, dataset=d) for s in (self.a, self.b) for d in ("latest", "daily")],
                  [self.policy(self.a), self.policy(self.b, dataset="daily")])
        editor = self.editor()
        editor.p_scope.setCurrentText("listing")
        editor.select_target(editor.p_target, self.lx.id)
        editor.p_source.setCurrentIndex(editor.p_source.findData(self.b.id))
        editor.add_source()
        editor.put_policy()
        editor.validate_draft()
        editor.apply_draft()
        self.assertEqual(self.router.resolve(self.request()).candidates[0].source_id, self.b.id)
        self.assertEqual(self.router.resolve(self.request(dataset="daily")).policy_scope, "kind")
        editor.p_enabled.setChecked(False)
        editor.put_policy(); editor.validate_draft(); editor.apply_draft()
        self.assertEqual(self.latest_row()["route_error"], "disabled")
        editor.remove_policy(); editor.validate_draft(); editor.apply_draft()
        self.assertEqual(self.router.resolve(self.request()).policy_scope, "kind")
        self.assertEqual(self.latest_row()["selected_source_id"], self.a.id)
        self.assertEqual(self.settings.access_history(), [])
        self.assertEqual(self.settings.scope()[0], 1)

    def test_mapping_form_validation_backup_and_stale_preview(self):
        editor = self.editor()
        editor.load_mapping(0)
        original = editor.config
        editor.m_fields["currency"].setText("USD")
        editor.put_mapping(); editor.validate_draft()
        self.assertFalse(editor.apply_button.isEnabled())
        self.assertIn("currency", editor.message.text())
        editor.config = original
        editor.validate_draft()
        self.catalog.add_instrument("Concurrent synthetic writer")
        editor.apply_draft()
        self.assertIn("stale_configuration", editor.message.text())
        self.assertEqual(self.router.configuration().base_version, original.base_version)
        editor.validate_draft(); editor.apply_draft()
        self.assertEqual(self.router.configuration().base_version, original.base_version + 1)
        self.assertIn("Backup:", editor.message.text())
        backup = editor.message.text().split("Backup: ")[1].split(". Обновление")[0]
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as other:
            from capital_observatory.source_routing import SourceRouter
            self.assertEqual(SourceRouter(other, registry()).configuration(), original)

    def test_ui_reads_and_unstaged_edits_never_refresh(self):
        panel = DataStatusPanel(self.catalog, registry=registry(), clock=lambda: self.clock.now)
        self.addCleanup(panel.close)
        panel.resize(720, 560)
        panel.show()
        before = self.path.read_bytes()
        for _ in range(3):
            QTest.mouseClick(panel.read_button, Qt.MouseButton.LeftButton)
            self.app.processEvents()
        self.assertEqual(panel.datasets.rowCount(), 2)
        self.assertIn("Обязательных наборов: 1", panel.summary.text())
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(self.a_loader.calls, [])
        editor = self.editor()
        editor.validate_draft()
        self.assertTrue(editor.apply_button.isEnabled())
        editor.m_fields["external_id"].setText("EDITED")
        self.assertFalse(editor.apply_button.isEnabled())
        self.assertIsNone(editor.preview)
        editor.show()
        editor.m_fields["external_id"].setFocus()
        QTest.keyClick(editor.m_fields["external_id"], Qt.Key.Key_Tab)
        self.app.processEvents()

    def test_missing_mapping_unsupported_dataset_and_removed_coverage_are_visible(self):
        request = replace(self.request(), dataset="payments", scope="instrument", target=self.x.id,
                          unit="cash_flow", semantics="scheduled")
        self.set_scope((self.request(), request))
        self.assertEqual(self.status.read()["scope_count"], 2)
        row = next(r for r in self.status.read()["datasets"] if r["request"]["dataset"] == "payments")
        self.assertEqual(row["route_error"], "unassigned")
        self.grant(); self.executor().refresh()
        self.set_scope(())
        self.assertFalse(any(r["in_scope"] for r in self.status.read()["datasets"]))
        self.assertTrue(self.status.read()["runs"])

    def test_active_pending_read_does_not_recover_expired_lease(self):
        run = self.coordinator.acquire([self.request()], trigger="manual")
        self.clock.advance(300)
        before = self.path.read_bytes()
        snapshot = self.status.read()
        self.assertEqual(snapshot["state"]["active_run_id"], run.run_id)
        self.assertEqual(snapshot["pending_tasks"], 1)
        self.assertEqual(snapshot["runs"][0]["status"], "running")
        self.assertEqual(before, self.path.read_bytes())

    def test_two_instruments_and_separate_daily_api_survive_restart(self):
        self.save([self.mapping(self.a), self.mapping(self.b, self.ly), self.mapping(self.b, dataset="daily")],
                  [self.policy(self.a, "listing", self.lx.id), self.policy(self.b, "listing", self.ly.id),
                   self.policy(self.b, "listing", self.lx.id, dataset="daily")])
        daily_request = self.request(dataset="daily")
        self.set_scope((self.request(), self.request(self.ly)))
        self.grant(); self.grant(self.b)
        self.executor().refresh()
        self.clock.advance(60)
        run = self.coordinator.acquire([daily_request], trigger="backfill")
        self.results.commit(run.token, daily_request, DownloadResult(mapping=self.mapping(self.b, dataset="daily"),
            adapter_version="test-v1", checked_at=self.clock.now,
            daily=(DailyValue(self.quote(), self.clock.now.date(), "confirmed"),)))
        self.coordinator.finish(run.token)
        with Catalog(self.path) as other:
            snapshot = DataStatus(other, registry(), clock=lambda: self.clock.now).read()
        actual = {(r["request"]["target"], r["request"]["dataset"]): r["actual_source_id"] for r in snapshot["datasets"]}
        self.assertEqual(actual, {(self.lx.id, "latest"): self.a.id, (self.ly.id, "latest"): self.b.id,
                                  (self.lx.id, "daily"): self.b.id})

    def test_unknown_and_mixed_observation_dates_do_not_use_check_time(self):
        from datetime import timedelta
        from decimal import Decimal
        run = self.coordinator.acquire([self.request()], trigger="manual")
        self.results.commit(run.token, self.request(), DownloadResult(mapping=self.mapping(), adapter_version="test-v1",
            checked_at=self.clock.now, latest=(self.quote(market_date=None, quality="incomplete"),
                self.quote(field="accrued_interest", value=Decimal(0), market_date=self.clock.now.date() - timedelta(days=3)))))
        self.coordinator.finish(run.token)
        row = self.latest_row()
        self.assertEqual(row["unknown_dates"], 1)
        self.assertEqual(row["observation_count"], 2)
        self.assertEqual(row["observation_dates"], [(self.clock.now.date() - timedelta(days=3)).isoformat()])
        self.assertNotIn(row["checked_at"], row["observation_dates"])

    def test_concurrent_commit_retries_read_without_writes(self):
        original = self.status._read
        calls = []
        def change_once(now):
            result = original(now)
            if not calls:
                with Catalog(self.path) as other:
                    other.add_instrument("Concurrent synthetic instrument")
            calls.append(1)
            return result
        with patch.object(self.status, "_read", side_effect=change_once):
            self.status.read()
        self.assertEqual(len(calls), 2)
        with patch.object(self.status, "_revision", side_effect=range(6)):
            with self.assertRaises(CatalogError):
                self.status.read()
