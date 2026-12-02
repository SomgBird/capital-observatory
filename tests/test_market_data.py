from contextlib import closing, redirect_stdout, redirect_stderr
from dataclasses import replace
from datetime import date, datetime, timedelta, UTC
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from capital_observatory.catalog import Catalog, CatalogError, SCHEMA
from capital_observatory.__main__ import main
from capital_observatory.legacy_market import preview_legacy_market, apply_legacy_market
from capital_observatory.market_data import MarketStore, MarketDataError, QuoteValue, DailyValue, FxValue
from capital_observatory.migrations import SCHEMA_V2


FIXTURE = Path(__file__).parent / "fixtures/market_legacy.json"
NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


def create_v1(path):
    # Frozen MD-01 baseline, not the current constructor.
    with closing(sqlite3.connect(path)) as db:
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("PRAGMA user_version=1")
        db.commit()


class MigrationTests(unittest.TestCase):
    def test_v1_upgrade_preserves_ids_and_backup_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            create_v1(path)
            with Catalog(path) as catalog:
                instrument = catalog.add_instrument("Существующий инструмент")
                listing = catalog.add_listing(instrument.id, "MOEX", "TEST1", "TESTAAA", lot_size="10.00000000001")
                catalog.add_identifier(instrument.id, "legacy:portfolio-moex", "TESTAAA")
                original = catalog._version()
                with self.assertRaises(MarketDataError):
                    MarketStore(catalog)
                backup = catalog.migrate(target_version=2)
                self.assertEqual(catalog.schema_version, 2)
                self.assertEqual(catalog._version(), original)
                self.assertEqual(catalog.listings(), (listing,))
                self.assertIsNone(catalog.migrate(target_version=2))
                self.assertEqual(len(catalog.db.execute("SELECT * FROM schema_migration").fetchall()), 1)
                restored = Path(tmp) / "restored.sqlite3"
                shutil.copyfile(backup, restored)
                with Catalog(restored) as prior:
                    self.assertEqual(prior.schema_version, 1)
                    self.assertEqual(prior._version(), original)
                    self.assertEqual(prior.resolve("legacy:portfolio-moex", "TESTAAA"), instrument.id)

    def test_failed_migration_rolls_back_all_ddl_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            create_v1(path)
            with Catalog(path) as catalog:
                instrument = catalog.add_instrument("A")
                with patch("capital_observatory.catalog.SCHEMA_V2", SCHEMA_V2[:2] + ("INVALID SQL",)):
                    with self.assertRaises(sqlite3.Error):
                        catalog.migrate(target_version=2)
                self.assertEqual(catalog.schema_version, 1)
                self.assertEqual(catalog.instruments(), (instrument,))
                self.assertFalse(catalog.db.execute("SELECT name FROM sqlite_master WHERE name='data_source'").fetchall())
                catalog.migrate(target_version=2)
                self.assertEqual(catalog.schema_version, 2)

    def test_concurrent_write_after_backup_requires_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            create_v1(path)
            with Catalog(path) as catalog:
                original_backup = catalog.backup
                def backup_then_write():
                    copied = original_backup()
                    with Catalog(path) as other:
                        other.add_instrument("Другой writer после backup")
                    return copied
                with patch.object(catalog, "backup", side_effect=backup_then_write):
                    with self.assertRaisesRegex(CatalogError, "после резервной копии"):
                        catalog.migrate(target_version=2)
                self.assertEqual(catalog.schema_version, 1)
                self.assertEqual(len(catalog.instruments()), 1)
                catalog.migrate(target_version=2)
                self.assertEqual(catalog.schema_version, 2)


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.catalog = Catalog(self.root / "market.sqlite3", create=True)
        self.addCleanup(self.catalog.close)
        item = self.catalog.add_instrument("Условный инструмент")
        self.listing = self.catalog.add_listing(item.id, "MOEX", "TEST", "AAA", lot_size=1)
        self.store = MarketStore(self.catalog, clock=lambda: NOW)
        self.source = self.store.add_source("manual-test", "Тестовый источник")

    def quote(self, **updates):
        data = dict(listing_id=self.listing.id, field="price", value=Decimal("123.1234567890123456789"),
                    unit="currency_per_security", currency="RUB", quality="verified",
                    observed_at=NOW-timedelta(hours=2), retrieved_at=NOW-timedelta(hours=1))
        data.update(updates)
        return QuoteValue(**data)

    def test_exact_values_utc_roundtrip_zero_and_negative_yield(self):
        q = self.quote(observed_at=(NOW-timedelta(hours=2)).astimezone(timezone_moscow()))
        zero = self.quote(field="accrued_interest", value=Decimal("0"))
        negative = self.quote(field="yield_pct", value=Decimal("-0.125"), unit="percent_per_year", currency=None)
        self.store.save(self.source.id, latest=(q, zero, negative))
        with Catalog(self.catalog.path) as reopened:
            rows = MarketStore(reopened).latest()
        self.assertEqual({r.quote.value for r in rows}, {q.value, Decimal(0), Decimal("-0.125")})
        self.assertEqual(next(r.quote.observed_at for r in rows if r.quote.field == "price"), NOW-timedelta(hours=2))
        raw = self.catalog.db.execute("SELECT value,typeof(value) FROM market_quote_latest WHERE field='price'").fetchone()
        self.assertEqual(tuple(raw), ("123.1234567890123456789", "text"))

    def test_sources_and_listings_are_independent_and_fk_protected(self):
        other = self.store.add_source("second", "Другой")
        q = self.quote()
        self.store.save(self.source.id, latest=(q,))
        self.store.save(other.id, latest=(replace(q, value=Decimal(1)),))
        self.assertEqual(len(self.store.latest()), 2)
        before = self.store.version()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save(self.source.id, latest=(replace(q, listing_id="missing"),))
        self.assertEqual(self.store.version(), before)
        with self.assertRaises(MarketDataError):
            self.store.save("missing", latest=(q,))
        with self.assertRaisesRegex(MarketDataError, "Повтор ключа"):
            self.store.save(self.source.id, latest=(q, q))
        self.assertEqual(self.store.version(), before)

    def test_new_price_with_null_accrued_keeps_old_accrued_date(self):
        price = self.quote()
        accrued = self.quote(field="accrued_interest", value=Decimal("24"))
        self.store.save(self.source.id, latest=(price, accrued))
        later = dict(observed_at=NOW, retrieved_at=NOW)
        self.store.save(self.source.id, latest=(replace(price, value=Decimal("120"), **later),
                                               replace(accrued, value=None, missing_reason="нет НКД", **later)))
        by_field = {r.quote.field: r.quote for r in self.store.latest()}
        self.assertEqual(by_field["accrued_interest"], accrued)
        self.assertEqual(by_field["price"].observed_at, NOW)
        self.assertEqual(by_field["price"].value, 120)

    def test_missing_is_not_zero_and_invalid_batch_rolls_back(self):
        missing = self.quote(value=None, missing_reason="нет цены")
        self.store.save(self.source.id, latest=(missing,))
        self.assertIsNone(self.store.latest()[0].quote.value)
        before = self.store.version()
        for bad in (self.quote(value=1.1), self.quote(value=Decimal("NaN")), self.quote(value=0),
                    self.quote(observed_at=NOW.replace(tzinfo=None)), self.quote(currency=None),
                    self.quote(observed_at=NOW+timedelta(days=1)), self.quote(value=None, missing_reason=None)):
            with self.subTest(bad=bad), self.assertRaises(MarketDataError):
                self.store.save(self.source.id, latest=(self.quote(field="lot_size", unit="securities_per_lot", value=Decimal(10)), bad))
            self.assertEqual(self.store.version(), before)

    def test_idempotence_older_cache_and_explicit_correction_audit(self):
        q = self.quote()
        self.store.save(self.source.id, latest=(q,))
        version = self.store.version()
        self.assertEqual(self.store.save(self.source.id, latest=(q,)), 0)
        self.store.save(self.source.id, latest=(replace(q, value=Decimal(9), observed_at=q.observed_at-timedelta(days=1)),))
        self.assertEqual(self.store.version(), version)
        self.store.save(self.source.id, latest=(replace(q, value=Decimal(9), quality="legacy_unverified", observed_at=NOW, retrieved_at=NOW),))
        self.assertEqual(self.store.version(), version)
        with self.assertRaises(MarketDataError):
            self.store.save(self.source.id, latest=(replace(q, value=Decimal(99)),))
        self.store.save(self.source.id, latest=(replace(q, value=Decimal(99)),), correction_reason="Исправлена опечатка")
        history = self.catalog.db.execute("SELECT * FROM market_quote_correction").fetchall()
        self.assertEqual(len(history), 1)
        self.assertEqual(json.loads(history[0]["previous_json"])["value"], str(q.value))

    def test_daily_is_separate_and_confirmed_cannot_be_replaced_by_preliminary(self):
        q = self.quote(market_date=date(2026, 11, 29))
        confirmed = DailyValue(q, date(2026, 11, 29), "confirmed")
        self.store.save(self.source.id, daily=(confirmed,))
        self.assertEqual(self.store.latest(), ())
        self.store.save(self.source.id, daily=(replace(confirmed, finality="preliminary", quote=replace(q, value=Decimal(1))),))
        self.assertEqual(self.store.daily()[0].quote.value, q.value)
        self.assertEqual(self.store.save(self.source.id, daily=(confirmed,)), 0)
        correction = replace(confirmed, quote=replace(q, value=Decimal(2)))
        with self.assertRaises(MarketDataError):
            self.store.save(self.source.id, daily=(correction,))
        self.store.save(self.source.id, daily=(correction,), correction_reason="Исправленный close")
        self.assertEqual(self.store.daily()[0].revision, 2)
        self.assertEqual(len(self.store.daily(history=True)), 2)

    def test_preliminary_daily_promotes_and_bad_session_rejects(self):
        q = self.quote(market_date=date(2026, 11, 29))
        initial = DailyValue(q, date(2026, 11, 29), "preliminary")
        self.store.save(self.source.id, daily=(initial,))
        self.store.save(self.source.id, daily=(replace(initial, finality="confirmed"),))
        self.assertEqual(self.store.daily()[0].finality, "confirmed")
        with self.assertRaises(MarketDataError):
            self.store.save(self.source.id, daily=(replace(initial, session_date=date(2026, 11, 28)),))

    def test_fx_dates_pair_nominal_one_and_correction_revisions(self):
        first = FxValue("JPY", "RUB", date(2026, 11, 25), Decimal("0.532100000000000001"), NOW, "verified")
        future = replace(first, rate_date=date(2026, 11, 26), rate=Decimal("0.6"))
        self.store.save(self.source.id, fx=(first, future))
        self.assertEqual([v.fx for v in self.store.fx_rates(as_of=date(2026, 11, 25))], [first])
        self.assertEqual(self.store.save(self.source.id, fx=(first,)), 0)
        corrected = replace(first, rate=Decimal("0.55"))
        with self.assertRaises(MarketDataError):
            self.store.save(self.source.id, fx=(corrected,))
        self.store.save(self.source.id, fx=(corrected,), correction_reason="Пересмотр источника")
        self.assertEqual(len(self.store.fx_rates(history=True)), 3)
        with self.assertRaises(MarketDataError):
            self.store.save(self.source.id, fx=(replace(first, base_currency="RUB"),))

    def test_disabled_source_cannot_write_and_no_sync_success_is_fabricated(self):
        disabled = self.store.add_source("blocked", "Отключён", access_status="disabled")
        with self.assertRaises(MarketDataError):
            self.store.save(disabled.id, latest=(self.quote(),))
        self.assertEqual(self.store.imports(), ())
        tables = {row[0] for row in self.catalog.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('ledger_entry', tables)
        self.assertEqual(self.catalog.db.execute('SELECT COUNT(*) FROM portfolio').fetchone()[0], 0)
        self.assertEqual(self.catalog.db.execute('SELECT COUNT(*) FROM account').fetchone()[0], 0)
        self.assertIsNone(self.catalog.db.execute("SELECT last_success_at FROM sync_state").fetchone()[0])


def timezone_moscow():
    from datetime import timezone
    return timezone(timedelta(hours=3))


class LegacyMarketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "cache.json"
        shutil.copyfile(FIXTURE, self.path)
        self.catalog = Catalog(self.root / "catalog.sqlite3", create=True)
        self.addCleanup(self.catalog.close)
        self.catalog.apply_legacy(self.catalog.preview_legacy(self.path))

    def test_preview_apply_repeat_restore_and_unknown_price_semantics(self):
        store = MarketStore(self.catalog)
        before = self.path.read_bytes()
        preview = preview_legacy_market(self.catalog, self.path)
        self.assertEqual(store.latest(), ())
        self.assertTrue(preview.warnings)
        backup, count = apply_legacy_market(self.catalog, preview)
        self.assertGreater(count, 0)
        self.assertEqual(self.path.read_bytes(), before)
        price = next(r.quote for r in store.latest() if r.quote.field == "price" and r.quote.value is not None)
        self.assertEqual(price.value, Decimal("93.1234567890123456789"))
        self.assertIsNone(price.observed_at)
        self.assertIsNone(price.market_date)
        self.assertEqual(price.unit, "unknown")
        self.assertEqual(price.raw_market_time, "2026-11-25 23:50:49")
        self.assertEqual(price.retrieved_at, datetime(2026, 11, 25, 22, 59, 2, tzinfo=UTC))
        self.assertEqual(store.daily(), ())
        self.assertEqual(store.fx_rates()[0].fx.rate_date, date(2026, 11, 25))
        version = store.version()
        _, count = apply_legacy_market(self.catalog, preview_legacy_market(self.catalog, self.path))
        self.assertEqual(count, 0)
        self.assertEqual(store.version(), version)
        self.assertEqual(len(store.imports()), 1)
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as prior:
            self.assertEqual(MarketStore(prior).latest(), ())
        post = self.catalog.backup()
        shutil.copyfile(post, restored)
        with Catalog(restored) as after:
            self.assertEqual(MarketStore(after).version(), version)

    def test_stale_market_preview_and_changed_file_are_rejected(self):
        preview = preview_legacy_market(self.catalog, self.path)
        MarketStore(self.catalog).add_source("concurrent", "Другой writer")
        with self.assertRaisesRegex(MarketDataError, "изменились"):
            apply_legacy_market(self.catalog, preview)
        preview = preview_legacy_market(self.catalog, self.path)
        self.path.write_bytes(self.path.read_bytes() + b"\n")
        with self.assertRaisesRegex(MarketDataError, "Исходник изменился"):
            apply_legacy_market(self.catalog, preview)

    def test_cli_market_preview_import_and_read(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            for args in (("market-preview", str(self.path)), ("market-import", str(self.path), "--apply"), ("market",)):
                self.assertEqual(main(["--db", str(self.catalog.path), *args]), 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn('"last_sync_success_at": null', out.getvalue())

    def test_missing_mapping_and_invalid_fx_date_never_create_records(self):
        with self.assertRaises(MarketDataError):
            preview_legacy_market(self.catalog, self.path, scope="other")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        del data["fx"]["date"]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(MarketDataError):
            preview_legacy_market(self.catalog, self.path)
        self.assertEqual(MarketStore(self.catalog).sources(), ())

    def test_invalid_legacy_face_is_explicitly_missing_and_zero_accrued_is_valid(self):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["quotes"]["TESTAAA"]["face"] = 0
        self.path.write_text(json.dumps(data), encoding="utf-8")
        preview = preview_legacy_market(self.catalog, self.path)
        face = next(q for q in preview.quotes if q.field == "face_value")
        self.assertIsNone(face.value)
        self.assertEqual(face.quality, "incomplete")
        self.assertIn("face=0", face.missing_reason)
        self.assertTrue(any("face=0" in message for message in preview.warnings))
        self.assertEqual(next(q for q in preview.quotes if q.field == "accrued_interest").value, 0)
