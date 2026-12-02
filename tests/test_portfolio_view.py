"""S1.1 local financial integration; synthetic positions, no personal files."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, UTC
from decimal import Decimal as D, localcontext
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.legacy import storage
from capital_observatory.market_data import MarketStore, QuoteValue, FxValue
from capital_observatory.market_results import MarketResults, DownloadResult
from capital_observatory.portfolio_view import PortfolioMarketService, PositionBinding, plan_purchases
from capital_observatory.source_routing import SourceRouter, SourceMapping, SourcePolicy, SourceConfiguration, RouteRequest
from capital_observatory.sync import RefreshCoordinator
from tests.test_source_routing import registry


NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)
FIXTURE = Path(__file__).parent / 'fixtures/portfolio_transition.json'


class PortfolioFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'catalog.sqlite3'
        self.catalog = Catalog(self.path, create=True)
        self.addCleanup(self.catalog.close)
        self.market = MarketStore(self.catalog, clock=lambda: NOW)
        self.source = self.market.add_source('local-cache', 'Сохранённый кэш')
        self.data = storage.load(FIXTURE)
        self.listings = []
        for ticker, lot in (('AAA', 10), ('BBB', 1)):
            instrument = self.catalog.add_instrument(ticker, kind='equity')
            self.listings.append(self.catalog.add_listing(instrument.id, 'MOEX', 'TEST', ticker,
                                lot_size=str(lot), trading_currency='RUB', settlement_currency='RUB'))
        self.bindings = tuple(PositionBinding(t, l.id, D(n), self.source.id)
                              for t, l, n in zip(('AAA', 'BBB'), self.listings, (10, 1)))
        self.service = PortfolioMarketService(self.catalog, clock=lambda: NOW)

    def quote(self, listing, field, value, **kwargs):
        return QuoteValue(**dict(listing_id=listing.id, field=field, value=D(value) if value is not None else None,
                        unit='securities_per_lot' if field == 'lot_size' else 'currency_per_security',
                        currency=None if field == 'lot_size' else 'RUB', market_date=NOW.date(),
                        retrieved_at=NOW, quality='verified', **kwargs))

    def save_equities(self, *, source=None, price_day=None):
        quotes = []
        for listing, price, lot in zip(self.listings, (10, 50), (10, 1)):
            q = self.quote(listing, 'price', price)
            if price_day is not None:
                q = replace(q, market_date=price_day)
            quotes.extend((q, self.quote(listing, 'lot_size', lot)))
        self.market.save(source or self.source.id, latest=tuple(quotes))

    def bond(self, *, face_currency='RUB', accrued='24'):
        instrument = self.catalog.add_instrument('Облигация', kind='bond', face_currency=face_currency)
        listing = self.catalog.add_listing(instrument.id, 'MOEX', 'BOND' + accrued, 'BOND',
                    lot_size='1', trading_currency='RUB', settlement_currency='RUB')
        quotes = (replace(self.quote(listing, 'price', 93), unit='percent_of_face', currency=None),
                  self.quote(listing, 'lot_size', 1),
                  replace(self.quote(listing, 'face_value', 1000), currency=face_currency),
                  self.quote(listing, 'accrued_interest', accrued))
        self.market.save(self.source.id, latest=quotes)
        data = dict(groups=[dict(name='Облигации', target=D(100))],
                    assets=[dict(ticker='BOND', group='Облигации', target=D(100), lots=10)], quotes={})
        return data, (PositionBinding('BOND', listing.id, D(1), self.source.id),)


class PortfolioViewTests(PortfolioFixture, unittest.TestCase):
    def test_database_prices_replace_file_cache_baseline_and_no_writes(self):
        self.save_equities()
        data = deepcopy(self.data)
        data['quotes']['AAA']['price'] = D(999999)
        original, db = deepcopy(data), self.path.read_bytes()
        for _ in range(5):
            snapshot = self.service.read(data, self.bindings)
            self.assertEqual(snapshot.known_value, D(250))
            with self.assertRaisesRegex(CatalogError, 'Подтвердите'):
                plan_purchases(snapshot, D(1000))
            plan = plan_purchases(snapshot, D(1000), acknowledge_warnings=True)
            self.assertEqual((plan.counts, plan.remaining), ((4, 11), D(50)))
            self.assertEqual(plan.after_values, (D(600), D(600)))
            self.assertEqual(plan.after_weights, (D(48), D(48)))
            self.assertEqual(plan.before_weights, (D(80), D(20)))
        self.assertEqual(data, original)
        self.assertEqual(self.path.read_bytes(), db)
        # Same instrument read by independent consumers shares the market facts.
        with Catalog(self.path) as other:
            self.assertEqual(PortfolioMarketService(other, clock=lambda: NOW).read(data, self.bindings), snapshot)

    def test_missing_price_is_partial_not_zero_and_blocks_plan(self):
        self.market.save(self.source.id, latest=(self.quote(self.listings[0], 'price', 10),
                                               self.quote(self.listings[0], 'lot_size', 10)))
        snapshot = self.service.read(self.data, self.bindings)
        self.assertEqual(snapshot.known_value, D(200))
        self.assertFalse(snapshot.complete)
        self.assertIsNone(snapshot.positions[1].value)
        with self.assertRaisesRegex(CatalogError, 'Нет значения'):
            plan_purchases(snapshot, D(1000), acknowledge_warnings=True)

    def test_empty_store_and_missing_mapping_have_no_fictitious_values(self):
        for bindings in ((), self.bindings):
            snapshot = self.service.read(self.data, bindings)
            self.assertFalse(snapshot.complete)
            self.assertTrue(all(p.value is None for p in snapshot.positions))
            self.assertTrue(snapshot.blockers)

    def test_unknown_unit_is_blocked_even_when_acknowledged(self):
        q = replace(self.quote(self.listings[0], 'price', 11), unit='unknown', quality='incomplete')
        self.market.save(self.source.id, latest=(q, self.quote(self.listings[0], 'lot_size', 10)))
        snapshot = self.service.read(self.data, self.bindings)
        self.assertIsNone(snapshot.positions[0].value)
        self.assertTrue(any('единицы' in b for b in snapshot.blockers))

    def test_stale_mixed_and_unknown_dates_remain_visible_without_date_forgery(self):
        self.save_equities(price_day=NOW.date() - timedelta(days=10))
        snapshot = self.service.read(self.data, self.bindings)
        self.assertTrue(snapshot.complete)
        self.assertIn('Смешанные даты полей оценки', snapshot.warnings)
        self.assertIn('Старая рыночная дата: price', snapshot.warnings)
        plan = plan_purchases(snapshot, D(1000), acknowledge_warnings=True)
        self.assertEqual(plan.counts, (4, 11))
        price = dict(snapshot.positions[0].evidence[0])
        self.assertEqual(price['market_date'], NOW.date() - timedelta(days=10))
        q = replace(self.quote(self.listings[0], 'price', 12), market_date=None, quality='incomplete')
        source = self.market.add_source('undated', 'Без даты')
        self.market.save(source.id, latest=(q, self.quote(self.listings[0], 'lot_size', 10)))
        snapshot = self.service.read(self.data, (replace(self.bindings[0], source_id=source.id), self.bindings[1]))
        self.assertIn('Неизвестна дата наблюдения: price', snapshot.warnings)
        self.assertIsNone(dict(snapshot.positions[0].evidence[0])['market_date'])

    def test_bond_9540_and_zero_accrued(self):
        for accrued, expected in (('24', 9540), ('0', 9300)):
            with self.subTest(accrued=accrued):
                data, bindings = self.bond(accrued=accrued)
                snapshot = self.service.read(data, bindings)
                self.assertEqual(snapshot.known_value, D(expected))
                self.assertTrue(snapshot.complete)

    def test_separate_nominal_fx_missing_then_old_rate_no_guard_or_network(self):
        data, bindings = self.bond(face_currency='USD')
        snapshot = self.service.read(data, bindings)
        self.assertIsNone(snapshot.positions[0].value)
        old = NOW.date() - timedelta(days=5)
        self.market.save(self.source.id, fx=(FxValue('USD', 'RUB', old, D(80), NOW, 'verified'),))
        before = self.path.read_bytes()
        snapshot = self.service.read(data, bindings, fx_sources={'USD': self.source.id})
        self.assertEqual(snapshot.known_value, D(744240))
        self.assertTrue(any('старый курс' in w for w in snapshot.warnings))
        plan = plan_purchases(snapshot, D(74424), acknowledge_warnings=True)
        self.assertEqual((plan.counts, plan.remaining), ((1,), D(0)))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(dict(snapshot.fx_rates), {'USD': D(80)})

    def test_lot_conflict_unknown_kind_and_conflicting_group_block(self):
        self.save_equities()
        snapshot = self.service.read(self.data, (replace(self.bindings[0], position_lot_size=D(1)), self.bindings[1]))
        self.assertTrue(any('лот' in b for b in snapshot.blockers))
        for kind in ('unknown', 'bond'):
            with self.catalog.transaction():
                self.catalog.db.execute('UPDATE instrument SET kind=? WHERE id=?', (kind, self.listings[0].instrument_id))
            snapshot = self.service.read(self.data, self.bindings)
            self.assertTrue(snapshot.blockers)

    def test_mapping_rejects_duplicate_unknown_and_same_instrument_twice(self):
        for bindings in ((self.bindings[0], self.bindings[0]),
                         (replace(self.bindings[0], ticker='UNKNOWN'),),
                         (replace(self.bindings[0], position_lot_size=D('NaN')),)):
            with self.assertRaises(CatalogError):
                self.service.read(self.data, bindings)
        alias = self.catalog.add_listing(self.listings[0].instrument_id, 'MOEX', 'OTHER', 'ALIAS', lot_size='10')
        with self.assertRaisesRegex(CatalogError, 'двойной'):
            self.service.read(self.data, (self.bindings[0], replace(self.bindings[1], listing_id=alias.id)))

    def test_fixed_snapshot_and_exact_money_independent_of_decimal_context(self):
        self.save_equities()
        price = D('10.123456789012345678901234567890123456789')
        self.market.save(self.source.id, latest=(replace(self.quote(self.listings[0], 'price', 10), value=price),),
                         correction_reason='synthetic precision')
        with localcontext() as ctx:
            ctx.prec = 3
            snapshot = self.service.read(self.data, self.bindings)
            plan = plan_purchases(snapshot, D(1000), acknowledge_warnings=True)
        self.assertEqual(snapshot.positions[0].value, D('202.469135780246913578024691357802469135780'))
        self.save_equities(source=self.market.add_source('another', 'Другой').id)
        self.assertEqual(plan_purchases(snapshot, D(1000), acknowledge_warnings=True), plan)

    def test_concurrent_read_retries_or_fails_instead_of_mixing_snapshots(self):
        self.save_equities()
        with patch.object(self.service, '_revision', side_effect=[(1, 0), (2, 0), (2, 0), (2, 0)]):
            self.assertEqual(self.service.read(self.data, self.bindings).known_value, D(250))
        with patch.object(self.service, '_revision', side_effect=[(n, 0) for n in range(6)]):
            with self.assertRaisesRegex(CatalogError, 'изменился'):
                self.service.read(self.data, self.bindings)

    def test_policy_receipt_fallback_source_and_failure_visible_after_restart(self):
        a, b = (self.market.add_source(code, code, kind='provider', access_status='unverified')
                for code in ('test-a', 'test-b'))
        mappings = tuple(SourceMapping(source.id, 'latest', 'listing', listing.id, listing.symbol,
                         'MOEX', 'TEST', 'shares', 'currency_per_security', 'RUB', 'snapshot')
                         for listing in self.listings for source in (a, b))
        router = SourceRouter(self.catalog, registry())
        router.apply(router.preview(SourceConfiguration(0, mappings, tuple(
            SourcePolicy('listing', listing.id, 'latest', (a.id, b.id), fallback_on='temporary_unavailable')
            for listing in self.listings))))
        coordinator = RefreshCoordinator(self.catalog, registry(), clock=lambda: NOW)
        results = MarketResults(self.catalog, coordinator=coordinator)
        requests = tuple(RouteRequest('listing', l.id, 'latest', 'currency_per_security', 'RUB', 'snapshot') for l in self.listings)
        run = coordinator.acquire(requests, trigger='manual')
        for i, (listing, request, price, lot) in enumerate(zip(self.listings, requests, (10, 50), (10, 1))):
            actual = a if i == 0 else b
            mapping = next(m for m in mappings if m.target == listing.id and m.source_id == actual.id)
            results.commit(run.token, request, DownloadResult(mapping=mapping, adapter_version='test-v1', checked_at=NOW,
                           latest=(self.quote(listing, 'price', price), self.quote(listing, 'lot_size', lot)),
                           failures=() if i == 0 else ('temporary_unavailable',)))
        coordinator.finish(run.token)
        success = coordinator.status()['last_success_at']
        failed_coordinator = RefreshCoordinator(self.catalog, registry(), clock=lambda: NOW + timedelta(days=3))
        failed_results = MarketResults(self.catalog, coordinator=failed_coordinator)
        failed = failed_coordinator.acquire(requests, trigger='manual')
        for request in requests:
            failed_results.reject(failed.token, request, 'schema')
        failed_coordinator.finish(failed.token)
        self.assertEqual(failed_coordinator.status()['last_success_at'], success)
        bindings = tuple(replace(binding, source_id=None) for binding in self.bindings)
        with Catalog(self.path) as reopened:
            service = PortfolioMarketService(reopened, registry(), clock=lambda: NOW + timedelta(days=3))
            before = self.path.read_bytes()
            snapshot = service.read(self.data, bindings)
            self.assertEqual(snapshot.known_value, D(250))
            self.assertEqual(snapshot.positions[0].actual_source_id, a.id)
            self.assertEqual(snapshot.positions[1].actual_source_id, b.id)
            self.assertEqual(snapshot.positions[1].fallback_reason, 'temporary_unavailable')
            self.assertEqual(snapshot.positions[1].run_id, run.run_id)
            self.assertTrue(any('последняя попытка' in w for w in snapshot.warnings))
            self.assertEqual(self.path.read_bytes(), before)
            plan_purchases(snapshot, D(1000), acknowledge_warnings=True)

    def test_fx_policy_uses_latest_prior_date_with_provenance(self):
        data, bindings = self.bond(face_currency='USD')
        source = self.market.add_source('test-a', 'FX API', kind='provider', access_status='unverified')
        mapping = SourceMapping(source.id, 'fx', 'fx', 'USD/RUB', 'USD-RUB',
                                unit='quote_per_base', currency='RUB', semantics='official_rate')
        router = SourceRouter(self.catalog, registry())
        router.apply(router.preview(SourceConfiguration(0, (mapping,),
                     (SourcePolicy('fx', 'USD/RUB', 'fx', (source.id,)),))))
        request = RouteRequest('fx', 'USD/RUB', 'fx', 'quote_per_base', 'RUB', 'official_rate')
        coordinator = RefreshCoordinator(self.catalog, registry(), clock=lambda: NOW)
        results = MarketResults(self.catalog, coordinator=coordinator)
        run = coordinator.acquire((request,), trigger='manual')
        results.commit(run.token, request, DownloadResult(mapping=mapping, adapter_version='test-v1', checked_at=NOW,
                       fx=(FxValue('USD', 'RUB', NOW.date() - timedelta(days=1), D(80), NOW, 'verified'),)))
        coordinator.finish(run.token)
        snapshot = PortfolioMarketService(self.catalog, registry(), clock=lambda: NOW).read(data, bindings)
        self.assertEqual(snapshot.known_value, D(744240))
        evidence = next(dict(e) for e in snapshot.positions[0].evidence if dict(e).get('dataset') == 'fx')
        self.assertEqual((evidence['source_id'], evidence['run_id']), (source.id, run.run_id))

    def test_future_observation_or_retrieval_blocks_estimate(self):
        q = replace(self.quote(self.listings[0], 'price', 10), market_date=NOW.date() + timedelta(days=1))
        self.market.save(self.source.id, latest=(q, self.quote(self.listings[0], 'lot_size', 10)))
        snapshot = self.service.read(self.data, self.bindings)
        self.assertIsNone(snapshot.positions[0].value)
        self.assertTrue(any('будущего' in b for b in snapshot.blockers))

    def test_cli_read_only_and_invalid_budget_mapping_error(self):
        self.save_equities()
        mapping = self.root / 'mapping.json'
        mapping.write_text(json.dumps({'bindings': [dict(ticker=b.ticker, listing_id=b.listing_id,
                              position_lot_size=str(b.position_lot_size), source_id=b.source_id) for b in self.bindings]}), encoding='utf-8')
        args = ['--db', str(self.path), 'positions', str(FIXTURE), '--mapping', str(mapping)]
        before = self.path.read_bytes()
        with patch('capital_observatory.portfolio_view.PortfolioMarketService', return_value=self.service), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args + ['--budget', '1000', '--acknowledge-warnings']), 0)
        self.assertEqual(json.loads(output.getvalue())['plan']['counts'], [4, 11])
        with patch('capital_observatory.portfolio_view.PortfolioMarketService', return_value=self.service), redirect_stderr(io.StringIO()):
            self.assertEqual(main(args + ['--budget', 'NaN', '--acknowledge-warnings']), 1)
            self.assertEqual(main(args + ['--budget', '1000']), 1)
        self.assertEqual(self.path.read_bytes(), before)


class PortfolioUiTests(PortfolioFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def panel(self):
        from PySide6.QtCore import QSettings
        from capital_observatory.ui import CatalogWindow
        window = CatalogWindow(self.catalog, settings=QSettings(str(self.root / 'ui.ini'), QSettings.Format.IniFormat))
        self.addCleanup(window.close)
        panel = window.portfolio_panel
        panel.service = self.service
        return window, panel

    def bind(self, panel):
        panel.set_positions(self.data)
        for binding, (listing, lot, source) in zip(self.bindings, panel.mapping_widgets):
            listing.setCurrentIndex(listing.findData(binding.listing_id))
            lot.setText(str(binding.position_lot_size))
            source.setCurrentIndex(source.findData(binding.source_id))

    def test_qt_empty_complete_stale_plan_and_invalidation_without_writes(self):
        self.save_equities(price_day=NOW.date() - timedelta(days=4))
        before = self.path.read_bytes()
        window, panel = self.panel()
        self.assertIn('Нет данных', panel.summary.text())
        self.bind(panel)
        window.tabs.setCurrentWidget(panel)
        window.show()
        for theme in ('Paper', 'Graphite'):
            window.theme.setCurrentText(theme)
            panel.evaluate()
            self.app.processEvents()
            self.assertEqual(panel.positions.rowCount(), 2)
            self.assertTrue(panel.plan_button.isEnabled())
            panel.calculate_plan()
            self.assertIsNone(panel.plan)
            panel.acknowledge.setChecked(True)
            panel.calculate_plan()
            self.assertEqual(panel.plan.counts, (4, 11))
        panel.budget.setText('2000')
        self.assertIsNone(panel.plan)
        self.assertIsNotNone(panel.snapshot)
        panel.mapping_widgets[0][1].setText('1')
        self.assertIsNone(panel.snapshot)
        self.assertFalse(panel.acknowledge.isChecked())
        self.assertFalse(panel.plan_button.isEnabled())
        self.assertEqual(self.path.read_bytes(), before)

    def test_qt_partial_no_false_weights_and_failed_load_clears_previous(self):
        window, panel = self.panel()
        self.bind(panel)
        panel.evaluate()
        self.assertIn('неизвестна', panel.summary.text())
        self.assertFalse(panel.plan_button.isEnabled())
        self.assertEqual(panel.positions.item(0, 3).text(), '—')
        self.assertEqual(panel.positions.item(0, 4).text(), '—')
        panel.load_file(self.root / 'missing.json')
        self.assertIsNone(panel.data)
        self.assertIsNone(panel.snapshot)
        self.assertFalse(panel.read_button.isEnabled())
        self.assertEqual(panel.mapping.rowCount(), 0)
