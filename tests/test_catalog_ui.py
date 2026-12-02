import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from capital_observatory.catalog import Catalog
from capital_observatory.ui import CatalogWindow
from capital_observatory.__main__ import main
from capital_observatory.market_data import MarketStore
from tests.test_market_data import create_v1


class CatalogUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = Catalog(self.root / "catalog.sqlite3", create=True)
        self.addCleanup(self.catalog.close)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.Format.IniFormat)
        self.window = CatalogWindow(self.catalog, settings=self.settings)
        self.addCleanup(self.window.close)

    def test_empty_preview_apply_filter_and_persisted_theme(self):
        self.window.show()
        self.app.processEvents()
        self.assertIn("Нет данных", self.window.summary.text())
        self.assertEqual(self.window.table.rowCount(), 0)
        self.assertFalse(self.window.apply_button.isEnabled())
        fixture = Path(__file__).parent / "fixtures/catalog_legacy.json"
        self.window.load_preview(fixture)
        self.assertEqual(self.window.preview_table.rowCount(), 3)
        self.assertEqual(self.window.table.rowCount(), 0)
        self.assertTrue(self.window.apply_button.isEnabled())
        self.window.apply_preview()
        self.assertEqual(self.window.table.rowCount(), 3)
        self.assertIn("Резервная копия", self.window.preview_status.text())
        self.assertFalse(self.window.apply_button.isEnabled())
        self.window.search.setFocus()
        QTest.keyClicks(self.window.search, "TEST1")
        self.assertEqual(self.window.table.rowCount(), 1)
        self.window.search.setText("no-match")
        self.assertEqual(self.window.table.rowCount(), 0)
        for theme in ("Graphite", "Paper", "Graphite"):
            self.window.theme.setCurrentText(theme)
            self.app.processEvents()
        self.assertEqual(self.settings.value("theme"), "Graphite")
        reopened = CatalogWindow(self.catalog, settings=self.settings)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.theme.currentText(), "Graphite")

    def test_bad_file_clears_previous_preview(self):
        self.window.load_preview(Path(__file__).parent / "fixtures/catalog_legacy.json")
        self.assertTrue(self.window.apply_button.isEnabled())
        self.window.load_preview(self.root / "missing.json")
        self.assertFalse(self.window.apply_button.isEnabled())
        self.assertIsNone(self.window.preview)
        self.assertIn("не выполнен", self.window.preview_status.text())

    def test_refresh_worker_owns_connection_and_startup_only_once(self):
        from tests.test_refresh import RefreshTests
        case = RefreshTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.grant()
        connections, threads = [], []
        def factory(catalog):
            connections.append(catalog)
            threads.append(threading.get_ident())
            return case.executor(catalog)
        window = CatalogWindow(case.catalog, settings=self.settings, refresh_factory=factory)
        self.addCleanup(window.close)
        window.show()
        window.startup_refresh()
        window.start_refresh("manual")  # Must join the current local worker.
        deadline = time.monotonic() + 5
        while window.refresh_worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(window.refresh_worker)
        self.assertEqual(len(case.a_loader.calls), 1)
        self.assertIsNot(connections[0], case.catalog)
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertIn("Успешно", window.refresh_status.text())
        self.assertTrue(window.refresh_button.isEnabled())
        case.clock.advance(48 * 3600)
        for theme in ("Paper", "Graphite"):
            window.theme.setCurrentText(theme)
            window.reload()
            window.hide(); window.show()
            window.startup_refresh()
            self.app.processEvents()
        self.assertEqual(len(case.a_loader.calls), 1)
        window.refresh_button.click()
        deadline = time.monotonic() + 5
        while window.refresh_worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(window.refresh_worker)
        self.assertEqual(len(case.a_loader.calls), 2)

    def test_history_backfill_worker_and_offline_checkpoint_view(self):
        from tests.test_history import HistoryTests
        case = HistoryTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        window = CatalogWindow(case.catalog, settings=self.settings, refresh_factory=case.executor)
        self.addCleanup(window.close)
        window.tabs.setCurrentWidget(window.history_panel)
        window.show()
        window.backfill_button.click()
        self.assertIn("YYYY-MM-DD", window.refresh_status.text())
        self.assertEqual(case.calls, [])
        window.history_from.setText("2026-11-25")
        window.history_till.setText("2026-12-02")
        window.backfill_button.click()
        deadline = time.monotonic() + 5
        while window.refresh_worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(window.refresh_worker)
        self.assertTrue(window.backfill_button.isEnabled())
        self.assertEqual(window.history_table.rowCount(), 1)
        self.assertEqual(window.daily_table.rowCount(), 8)
        self.assertEqual(window.history_table.item(0, 4).text(), "2026-12-02")
        self.assertIn("Общая дата", window.refresh_status.text())
        before, calls = case.path.read_bytes(), len(case.calls)
        for theme in ("Paper", "Graphite"):
            window.theme.setCurrentText(theme)
            window.resize(720, 820)
            window.reload()
            self.app.processEvents()
            self.assertEqual(window.width(), 720)
        self.assertEqual(case.path.read_bytes(), before)
        self.assertEqual(len(case.calls), calls)

    def test_refresh_without_access_shows_error_and_keeps_local_view(self):
        from tests.test_refresh import RefreshTests
        case = RefreshTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        window = CatalogWindow(case.catalog, settings=self.settings, refresh_factory=case.executor)
        self.addCleanup(window.close)
        window.startup_refresh()
        deadline = time.monotonic() + 5
        while window.refresh_worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(window.refresh_worker)
        self.assertIn("Ошибка", window.refresh_status.text())
        self.assertEqual(case.a_loader.calls, [])
        self.assertEqual(window.table.rowCount(), 2)
        self.assertTrue(window.refresh_button.isEnabled())
        self.assertIn("нет", window.footer.text())

    def test_result_provenance_fallback_and_error_read_without_writes(self):
        from tests import test_market_results as result_tests
        case = result_tests.MarketResultTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.commit(case.result(case.b, failures=("temporary_unavailable",)))
        run = case.start()
        case.results.reject(run.token, case.request(), "schema")
        case.coordinator.finish(run.token)
        baseline = case.path.read_bytes()
        window = CatalogWindow(case.catalog, settings=self.settings)
        self.addCleanup(window.close)
        window.tabs.setCurrentWidget(window.result_table)
        for theme, width in (("Paper", 720), ("Graphite", 1280)):
            window.theme.setCurrentText(theme)
            window.resize(width, 820)
            window.show()
            self.app.processEvents()
            self.assertEqual(window.result_table.rowCount(), 2)
            cells = [window.result_table.item(r, c).text() for r in range(2) for c in range(7)]
            self.assertIn("test-b", cells)
            self.assertIn("schema", cells)
            self.assertTrue(any("резерв: временная недоступность" in c for c in cells))
            self.assertLessEqual(window.tabs.width(), window.width())
        self.assertEqual(case.path.read_bytes(), baseline)

    def test_sync_footer_reads_saved_success_and_partial_without_starting_work(self):
        with self.catalog.transaction():
            self.catalog.db.execute("UPDATE sync_state SET last_success_at='2026-12-01T10:00:00.000000+00:00',"
                                    "last_attempt_at='2026-12-02T11:00:00.000000+00:00',last_status='partial'")
        before = self.catalog.path.read_bytes()
        self.window.reload()
        self.assertIn("01.12.2026 13:00:00 МСК", self.window.footer.text())
        self.assertIn("02.12.2026 14:00:00 МСК", self.window.footer.text())
        self.assertIn("частично", self.window.footer.text())
        self.assertIn("подтверждения доступа", self.window.footer.text())
        self.assertEqual(self.catalog.path.read_bytes(), before)

    def test_stale_preview_does_not_import(self):
        self.window.load_preview(Path(__file__).parent / "fixtures/catalog_legacy.json")
        self.catalog.add_instrument("Конкурентная запись")
        self.window.apply_preview()
        self.assertIn("Каталог изменился", self.window.preview_status.text())
        self.assertEqual(len(self.catalog.instruments()), 1)

    def test_desktop_entry_point_opens_explicit_database_and_event_loop(self):
        path = self.root / "desktop.sqlite3"
        with patch("capital_observatory.ui.QSettings", return_value=self.settings):
            QTimer.singleShot(25, self.app.quit)
            self.assertEqual(main(["--db", str(path)]), 0)
        with Catalog(path) as reopened:
            self.assertEqual(reopened.instruments(), ())

    def test_market_preview_apply_dates_missing_and_error(self):
        fixture = Path(__file__).parent / "fixtures/market_legacy.json"
        self.window.load_preview(fixture)
        self.window.apply_preview()
        self.window.load_market_preview(fixture)
        self.assertIsNone(self.window.preview)
        self.assertTrue(self.window.apply_button.isEnabled())
        self.assertEqual(MarketStore(self.catalog).latest(), ())
        self.window.apply_preview()
        self.assertEqual(self.window.tabs.currentWidget(), self.window.market_table)
        self.assertGreater(self.window.market_table.rowCount(), 0)
        self.assertEqual(self.window.daily_table.rowCount(), 0)
        self.assertEqual(self.window.fx_table.rowCount(), 2)
        self.assertIn("подтверждения доступа", self.window.footer.text())
        for row in range(self.window.market_table.rowCount()):
            self.assertEqual(self.window.market_table.item(row, 5).text(), "неизвестно")
        self.window.load_market_preview(self.root / "missing.json")
        self.assertFalse(self.window.apply_button.isEnabled())
        self.assertIsNone(self.window.market_preview)
        self.assertIn("не выполнен", self.window.preview_status.text())

    def test_v1_opens_readably_without_hidden_upgrade(self):
        path = self.root / "v1.sqlite3"
        create_v1(path)
        with Catalog(path) as legacy:
            window = CatalogWindow(legacy, settings=self.settings)
            try:
                self.assertFalse(window.market_import_button.isEnabled())
                self.assertIn("migrate --apply", window.footer.text())
                self.assertEqual(legacy.schema_version, 1)
            finally:
                window.close()
