from contextlib import closing, redirect_stdout, redirect_stderr
from dataclasses import replace
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from uuid import UUID

from capital_observatory.catalog import Catalog, CatalogError, decimal_text, valid_isin
from capital_observatory.__main__ import main
from capital_observatory.migrations import V1_COLUMNS, V2_COLUMNS, V3_COLUMNS, V4_COLUMNS, V5_COLUMNS, V6_COLUMNS, V7_COLUMNS, V8_COLUMNS


FIXTURE = Path(__file__).parent / "fixtures/catalog_legacy.json"


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "catalog.sqlite3"
        self.source = self.root / "legacy.json"
        shutil.copyfile(FIXTURE, self.source)
        self.catalog = Catalog(self.path, create=True)
        self.addCleanup(self.catalog.close)

    def change_source(self, mutate):
        data = json.loads(self.source.read_text(encoding="utf-8"))
        mutate(data)
        self.source.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def apply_fixture(self):
        preview = self.catalog.preview_legacy(self.source)
        self.catalog.apply_legacy(preview)
        return preview

    def test_schema_is_minimal_and_open_does_not_reset_data(self):
        tables = {row[0] for row in self.catalog.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables, set(V1_COLUMNS) | set(V2_COLUMNS) | set(V3_COLUMNS) | set(V4_COLUMNS) | set(V5_COLUMNS) | set(V6_COLUMNS) | set(V7_COLUMNS) | set(V8_COLUMNS))
        item = self.catalog.add_instrument("Инструмент")
        with Catalog(self.path, create=True) as reopened:
            self.assertEqual(reopened.instruments(), (item,))
            self.assertEqual(reopened.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_preview_is_read_only_and_apply_imports_catalog_only(self):
        before = self.source.read_bytes()
        preview = self.catalog.preview_legacy(self.source)
        self.assertEqual(len(preview.rows), 3)
        self.assertEqual(self.catalog.instruments(), ())
        self.assertIsNone(preview.rows[2].listing)
        self.assertIn("Торговый режим неизвестен; листинг не создан", preview.rows[2].warnings)
        backup = self.catalog.apply_legacy(preview)
        self.assertTrue(backup.is_file())
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(len(self.catalog.instruments()), 3)
        self.assertEqual(len(self.catalog.listings()), 2)
        self.assertTrue(all(i.kind == i.status == "unknown" and i.isin is None for i in self.catalog.instruments()))
        listing = self.catalog.listings()[0]
        self.assertIsNone(listing.trading_currency)  # legacy currency semantics are ambiguous
        self.assertEqual(listing.settlement_currency, "RUB")
        for row in preview.rows:
            UUID(row.instrument.id)
            self.assertEqual(self.catalog.resolve(preview.namespace, row.ticker), row.instrument.id)
        stored_fields = {r[1] for r in self.catalog.db.execute("PRAGMA table_info(instrument)")}
        self.assertTrue(stored_fields.isdisjoint({"lots", "target", "deposit", "price"}))

    def test_idempotent_reimport_and_reopen_keep_uuids(self):
        first = self.apply_fixture()
        version = self.catalog._version()
        with Catalog(self.path) as reopened:
            second = reopened.preview_legacy(self.source)
            self.assertEqual([r.instrument.id for r in first.rows], [r.instrument.id for r in second.rows])
            self.assertTrue(all(not r.new_instrument and not r.new_listing and not r.new_identifier for r in second.rows))
            reopened.apply_legacy(second)
            self.assertEqual(reopened._version(), version)

    def test_exact_decimal_roundtrip_without_binary_float(self):
        self.apply_fixture()
        lot = self.catalog.listings()[1].lot_size
        self.assertEqual(lot, Decimal("1.000000000000000001"))
        value, kind = self.catalog.db.execute("SELECT lot_size, typeof(lot_size) FROM trading_listing WHERE board='TEST2'").fetchone()
        self.assertEqual((value, kind), ("1.000000000000000001", "text"))
        self.assertEqual(decimal_text(Decimal("100.0000")), "100")
        self.assertEqual(decimal_text("0.0001000"), "0.0001")
        for invalid in (0, -1, True, 1.1, "NaN", "Infinity", "bad", "1e101", "1e-101"):
            with self.subTest(invalid=invalid), self.assertRaises(CatalogError):
                decimal_text(invalid)

    def test_same_symbol_in_distinct_contexts_does_not_merge_instruments(self):
        a = self.catalog.add_instrument("A")
        b = self.catalog.add_instrument("B")
        first = self.catalog.add_listing(a.id, "EXCHANGE", "BOARD1", "SAME", lot_size="10")
        second = self.catalog.add_listing(b.id, "EXCHANGE", "BOARD2", "SAME", lot_size=1)
        self.assertNotEqual(first.instrument_id, second.instrument_id)
        self.assertEqual(len(self.catalog.instruments()), 2)

    def test_multiple_listings_and_aliases_preserve_instrument_identity(self):
        item = self.catalog.add_instrument("A")
        self.catalog.add_listing(item.id, "MOEX", "BOARD1", "OLD", lot_size=1)
        self.catalog.add_listing(item.id, "MOEX", "BOARD2", "NEW", lot_size=10)
        self.catalog.add_identifier(item.id, "legacy:portfolio-moex", "TESTAAA")
        preview = self.catalog.preview_legacy(self.source)
        self.assertEqual(preview.rows[0].instrument.id, item.id)
        self.catalog.apply_legacy(preview)
        self.assertEqual(len(self.catalog.listings(item.id)), 3)
        self.assertEqual(len(self.catalog.instruments()), 3)

    def test_identifier_namespaces_are_independent(self):
        a = self.catalog.add_instrument("A")
        b = self.catalog.add_instrument("B")
        self.catalog.add_identifier(a.id, "feed-a", "SAME")
        self.catalog.add_identifier(b.id, "feed-b", "SAME")
        self.assertEqual(self.catalog.resolve("feed-a", "SAME"), a.id)
        self.assertEqual(self.catalog.resolve("feed-b", "SAME"), b.id)

    def test_fk_and_listing_and_identifier_uniqueness(self):
        item = self.catalog.add_instrument("A")
        self.catalog.add_listing(item.id, "MOEX", "TEST", "AAA")
        with self.assertRaises(sqlite3.IntegrityError):
            self.catalog.add_listing(item.id, "MOEX", "TEST", "AAA")
        with self.assertRaises(sqlite3.IntegrityError):
            self.catalog.add_listing("00000000-0000-0000-0000-000000000000", "MOEX", "TEST", "BBB")
        self.catalog.add_identifier(item.id, "legacy", "AAA")
        with self.assertRaises(sqlite3.IntegrityError):
            self.catalog.add_identifier(item.id, "legacy", "AAA")
        self.assertEqual(len(self.catalog.listings()), 1)

    def test_conflicting_listing_blocks_whole_batch(self):
        item = self.catalog.add_instrument("Другой инструмент")
        self.catalog.add_listing(item.id, "MOEX", "TEST1", "TESTAAA")
        preview = self.catalog.preview_legacy(self.source)
        self.assertTrue(preview.conflicts)
        with self.assertRaises(CatalogError):
            self.catalog.apply_legacy(preview)
        self.assertEqual(self.catalog.instruments(), (item,))
        self.assertIsNone(self.catalog.resolve(preview.namespace, "TESTAAA"))

    def test_failed_mid_batch_rolls_back_and_backup_can_be_restored(self):
        preview = self.catalog.preview_legacy(self.source)
        # An FK failure after the first row must undo the entire business operation.
        bad_listing = replace(preview.rows[1].listing, instrument_id="00000000-0000-0000-0000-000000000000")
        bad_row = replace(preview.rows[1], listing=bad_listing)
        broken = replace(preview, rows=(preview.rows[0], bad_row, preview.rows[2]))
        with self.assertRaises(CatalogError):
            self.catalog.apply_legacy(broken)
        self.assertEqual(self.catalog.instruments(), ())
        self.assertEqual(self.catalog.listings(), ())
        self.assertIsNone(self.catalog.resolve(preview.namespace, "TESTAAA"))
        self.apply_fixture()
        backup = self.catalog.backup()
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as copy:
            self.assertEqual(copy._version(), self.catalog._version())

    def test_source_or_catalog_changes_require_new_preview(self):
        preview = self.catalog.preview_legacy(self.source)
        self.source.write_bytes(self.source.read_bytes() + b"\n")
        with self.assertRaisesRegex(CatalogError, "файл изменился"):
            self.catalog.apply_legacy(preview)
        preview = self.catalog.preview_legacy(self.source)
        with Catalog(self.path) as other:
            other.add_instrument("Конкурентная запись")
        with self.assertRaisesRegex(CatalogError, "Каталог изменился"):
            self.catalog.apply_legacy(preview)
        self.assertEqual(len(self.catalog.instruments()), 1)

    def test_updated_null_or_omitted_listing_never_destroys_existing(self):
        self.apply_fixture()
        original = self.catalog.listings()
        self.change_source(lambda data: data["quotes"].update(TESTAAA={"board": "TEST1", "lot": None}, TESTBBB={}))
        preview = self.catalog.preview_legacy(self.source)
        self.assertFalse(preview.conflicts)
        self.catalog.apply_legacy(preview)
        self.assertEqual(self.catalog.listings(), original)

    def test_lot_change_is_a_visible_conflict_without_overwrite(self):
        self.apply_fixture()
        self.change_source(lambda data: data["quotes"]["TESTAAA"].update(lot=20))
        preview = self.catalog.preview_legacy(self.source)
        self.assertTrue(preview.conflicts)
        with self.assertRaises(CatalogError):
            self.catalog.apply_legacy(preview)
        self.assertEqual(self.catalog.listings()[0].lot_size, 10)

    def test_bad_input_never_changes_catalog(self):
        bad_values = ["[]", "{}", '{"assets":[],"assets":[],"quotes":{}}',
                      '{"assets":[],"quotes":{},"deposit":NaN}']
        for value in bad_values:
            self.source.write_text(value, encoding="utf-8")
            with self.subTest(value=value), self.assertRaises(CatalogError):
                self.catalog.preview_legacy(self.source)
        shutil.copyfile(FIXTURE, self.source)
        self.change_source(lambda data: data["assets"].append(data["assets"][0]))
        with self.assertRaises(CatalogError):
            self.catalog.preview_legacy(self.source)
        self.assertEqual(self.catalog.instruments(), ())

    def test_missing_board_is_preserved_without_fabrication(self):
        self.apply_fixture()
        item_id = self.catalog.resolve("legacy:portfolio-moex", "TESTCCC")
        self.assertEqual(self.catalog.listings(item_id), ())
        self.assertIsNone(next(i for i in self.catalog.instruments() if i.id == item_id).face_currency)

    def test_isin_links_multiple_legacy_symbols_and_rejects_bad_checksum(self):
        # Public checksum example, not portfolio data.
        self.assertEqual(valid_isin("US0378331005"), "US0378331005")
        with self.assertRaises(CatalogError):
            valid_isin("US0378331000")
        self.change_source(lambda data: [q.update(isin="US0378331005") for key, q in data["quotes"].items() if key != "TESTBBB"])
        self.apply_fixture()
        self.assertEqual(len(self.catalog.instruments()), 2)
        self.assertEqual(self.catalog.resolve("legacy:portfolio-moex", "TESTAAA"),
                         self.catalog.resolve("legacy:portfolio-moex", "TESTCCC"))

    def test_unsupported_or_foreign_database_is_not_modified(self):
        for version in (0, 2):
            path = self.root / f"foreign{version}.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE keep_me(value)")
                db.execute(f"PRAGMA user_version={version}")
            before = path.read_bytes()
            with self.assertRaises(CatalogError):
                Catalog(path, create=True)
            self.assertEqual(path.read_bytes(), before)

    def test_cli_error_and_offline_import(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["--db", str(self.path), "preview", str(self.source)]), 0)
            self.assertEqual(self.catalog.instruments(), ())
            self.assertEqual(main(["--db", str(self.path), "import", str(self.source), "--apply"]), 0)
            self.assertEqual(main(["--db", str(self.path), "list"]), 0)
            self.assertEqual(main(["--db", str(self.path), "preview", str(self.root / "missing.json")]), 1)
        self.assertIn("Ошибка", err.getvalue())
        self.assertEqual(len(self.catalog.instruments()), 3)


if __name__ == "__main__":
    unittest.main()
