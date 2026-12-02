"""PF-01 tests use only synthetic metadata and temporary databases."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from datetime import datetime, timedelta, UTC
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.market_data import MarketStore, QuoteValue, FxValue
from capital_observatory.migrations import SCHEMA_V8, V8_COLUMNS, V8_TRIGGERS
from capital_observatory.portfolios import PortfolioDirectory, PortfolioError
from tests.test_market_data import create_v1


NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


def rows(db, tables):
    return {t: tuple(sorted((tuple(r) for r in db.execute(f'SELECT * FROM "{t}"')), key=repr)) for t in tables}


class DirectoryFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'catalog.sqlite3'
        self.catalog = Catalog(self.path, create=True)
        self.addCleanup(self.catalog.close)
        self.directory = PortfolioDirectory(self.catalog, clock=lambda: NOW)


class PortfolioDirectoryTests(DirectoryFixture, unittest.TestCase):
    def test_empty_directory_contains_no_implicit_portfolio_account_or_money(self):
        self.assertEqual(self.catalog.schema_version, 8)
        self.assertEqual(self.directory.portfolios(), ())
        self.assertEqual(self.directory.accounts(), ())
        self.assertEqual(asdict(self.directory.context()), dict(portfolio_id=None, portfolios=(), accounts=(), links=()))

    def test_portfolio_crud_metadata_stable_identity_and_independent_changes(self):
        p = self.directory.create_portfolio('Образование', base_currency='RUB', description='Личная цель',
                    horizon_date='2040-09-01', goal='Оплата образования', benchmark='Ориентир', notes='Заметка', risk_level='Умеренный')
        other = self.directory.create_portfolio('Резерв', kind='virtual', base_currency='USD')
        updated = self.directory.update_portfolio(p.id, p.revision, name='Образование детей', notes='Изменено')
        self.assertEqual((updated.id, updated.created_at, updated.revision), (p.id, p.created_at, 2))
        self.assertEqual(updated.horizon_date, '2040-09-01')
        self.assertEqual(self.directory.portfolio(other.id), other)
        self.assertEqual(self.directory.update_portfolio(updated.id, updated.revision, notes='Изменено'), updated)
        self.directory.delete_portfolio(updated.id, updated.revision)
        with self.assertRaises(PortfolioError):
            self.directory.portfolio(p.id)

    def test_account_types_and_editing_real_type_keep_domain(self):
        for kind in ('broker', 'iis', 'bank', 'cash', 'virtual'):
            account = self.directory.create_account(kind, account_type=kind, institution='Организация', restrictions='Описание')
            self.assertEqual(account.account_type, kind)
        a = self.directory.create_account('Счёт')
        a = self.directory.update_account(a.id, 1, account_type='bank', notes='Исправлена классификация')
        self.assertEqual(a.account_type, 'bank')
        with self.assertRaises(PortfolioError):
            self.directory.update_account(a.id, a.revision, account_type='virtual')
        self.directory.delete_account(a.id, a.revision)

    def test_many_to_many_shared_account_and_two_accounts_in_portfolio(self):
        a, b = [self.directory.create_portfolio(name) for name in ('A', 'B')]
        x, y = [self.directory.create_account(name) for name in ('X', 'Y')]
        for p, account in ((a, x), (a, y), (b, x)):
            self.assertTrue(self.directory.link(p.id, account.id))
        before = self.path.read_bytes()
        self.assertFalse(self.directory.link(a.id, x.id))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual({account.id for account in self.directory.context(a.id).accounts}, {x.id, y.id})
        self.assertEqual({account.id for account in self.directory.context(b.id).accounts}, {x.id})
        self.assertEqual(len(self.directory.context().accounts), 2)
        self.assertTrue(self.directory.unlink(a.id, x.id))
        self.assertFalse(self.directory.unlink(a.id, x.id))
        self.assertEqual(self.directory.context(b.id).accounts, (x,))

    def test_real_virtual_isolation_service_and_raw_sql_constraints(self):
        real, virtual = [self.directory.create_portfolio(kind, kind=kind) for kind in ('real', 'virtual')]
        cash = self.directory.create_account('Реальный', account_type='cash')
        model = self.directory.create_account('Модель', account_type='virtual')
        for p, a in ((real, model), (virtual, cash)):
            with self.assertRaises(PortfolioError):
                self.directory.link(p.id, a.id)
            with self.assertRaises(sqlite3.IntegrityError), self.catalog.transaction():
                self.catalog.db.execute('INSERT INTO portfolio_account VALUES (?,?,?)', (p.id, a.id, NOW.isoformat()))
        self.assertTrue(self.directory.link(real.id, cash.id))
        for sql, args in (
            ('UPDATE portfolio SET kind=? WHERE id=?', ('virtual', real.id)),
            ('UPDATE portfolio SET base_currency=? WHERE id=?', ('USD', real.id)),
            ('UPDATE account SET account_type=? WHERE id=?', ('virtual', cash.id)),
            ('UPDATE portfolio_account SET account_id=? WHERE portfolio_id=?', (model.id, real.id)),
        ):
            with self.assertRaises(sqlite3.IntegrityError), self.catalog.transaction():
                self.catalog.db.execute(sql, args)
        self.assertEqual(self.directory.links()[0].account_id, cash.id)

    def test_foreign_keys_and_duplicate_links_cannot_bypass_application(self):
        p = self.directory.create_portfolio('A')
        a = self.directory.create_account('X')
        self.directory.link(p.id, a.id)
        for pair in ((p.id, a.id), (p.id, 'unknown'), ('unknown', a.id)):
            with self.assertRaises(sqlite3.IntegrityError), self.catalog.transaction():
                self.catalog.db.execute('INSERT INTO portfolio_account VALUES (?,?,?)', (*pair, NOW.isoformat()))
        self.assertEqual(self.catalog.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_archive_preserves_links_and_real_scope_including_unlinked_accounts(self):
        p = self.directory.create_portfolio('A')
        a = self.directory.create_account('X')
        unlinked = self.directory.create_account('Не распределён')
        self.directory.link(p.id, a.id)
        self.directory.update_portfolio(p.id, 1, status='archived')
        self.directory.update_account(a.id, 1, status='archived')
        self.assertEqual(len(self.directory.links()), 1)
        self.assertEqual({x.id for x in self.directory.context().accounts}, {a.id, unlinked.id})
        self.assertEqual(len(self.directory.context(p.id).links), 1)
        with self.assertRaises(PortfolioError):
            self.directory.link(p.id, unlinked.id)
        with self.assertRaises(sqlite3.IntegrityError), self.catalog.transaction():
            self.catalog.db.execute('INSERT INTO portfolio_account VALUES (?,?,?)', (p.id, unlinked.id, NOW.isoformat()))

    def test_virtual_context_never_enters_real_context(self):
        p = self.directory.create_portfolio('Реальный')
        v = self.directory.create_portfolio('Учебный', kind='virtual')
        account = self.directory.create_account('Учебный счёт', account_type='virtual')
        before = self.directory.context()
        self.directory.link(v.id, account.id)
        self.assertEqual(self.directory.context(), before)
        self.assertEqual(self.directory.context().portfolios, (p,))
        self.assertEqual(self.directory.context(v.id).accounts, (account,))
        self.assertNotIn('capital', asdict(self.directory.context()))

    def test_invalid_metadata_and_identity_changes_leave_database_unchanged(self):
        p = self.directory.create_portfolio('A')
        before = self.path.read_bytes()
        invalid = [dict(name=''), dict(name=' A '), dict(name='A\nB'), dict(name=True),
                   dict(kind='demo'), dict(base_currency='rub'), dict(base_currency=None),
                   dict(horizon_date='2027-02-30'), dict(horizon_date=1), dict(horizon_date='20271201'),
                   dict(status='deleted'), dict(notes='x' * 4001), dict(risk_level='x' * 201)]
        for data in invalid:
            with self.subTest(data=list(data)), self.assertRaises(CatalogError):
                self.directory.create_portfolio(**{'name': 'Valid', **data})
        for changes in ({'kind': 'virtual'}, {'base_currency': 'USD'}, {'revision': 2}, {'created_at': 'fake'}, {}):
            with self.assertRaises(PortfolioError):
                self.directory.update_portfolio(p.id, 1, **changes)
        self.assertEqual(self.path.read_bytes(), before)

    def test_linked_deletion_rejected_until_unlinked_with_revision_checks(self):
        p = self.directory.create_portfolio('A')
        a = self.directory.create_account('X')
        self.directory.link(p.id, a.id)
        for action, identity in ((self.directory.delete_portfolio, p.id), (self.directory.delete_account, a.id)):
            with self.assertRaises(PortfolioError):
                action(identity, 1)
        self.directory.unlink(p.id, a.id)
        updated = self.directory.update_portfolio(p.id, 1, description='После связи')
        with self.assertRaises(PortfolioError):
            self.directory.delete_portfolio(p.id, 1)
        self.directory.delete_portfolio(p.id, updated.revision)
        self.directory.delete_account(a.id, 1)

    def test_concurrent_metadata_edit_rejects_lost_update_and_survives_restart(self):
        p = self.directory.create_portfolio('A')
        with Catalog(self.path) as other:
            directory = PortfolioDirectory(other, clock=lambda: NOW + timedelta(seconds=10))
            updated = directory.update_portfolio(p.id, 1, name='Из другого окна')
        for revision in (1, True):
            with self.assertRaises(PortfolioError):
                self.directory.update_portfolio(p.id, revision, notes='Не должно затереть')
        self.assertEqual(self.directory.portfolio(p.id), updated)
        self.assertGreater(updated.updated_at, p.updated_at)

    def test_directory_and_context_do_not_touch_shared_market_or_sync(self):
        instrument = self.catalog.add_instrument('Общий инструмент', kind='equity')
        listing = self.catalog.add_listing(instrument.id, 'MOEX', 'TEST', 'AAA', lot_size='1')
        market = MarketStore(self.catalog, clock=lambda: NOW)
        source = market.add_source('local', 'Локальные данные')
        market.save(source.id, latest=(QuoteValue(listing_id=listing.id, field='price', value=Decimal('123.4567890123456789'),
                    unit='currency_per_security', currency='RUB', market_date=NOW.date(), retrieved_at=NOW, quality='verified'),),
                    fx=(FxValue('USD', 'RUB', NOW.date(), Decimal('80.123'), NOW, 'verified'),))
        tables = {r[0] for r in self.catalog.db.execute("SELECT name FROM sqlite_master WHERE type='table'")} - set(V8_COLUMNS)
        before = rows(self.catalog.db, tables)
        p, v = self.directory.create_portfolio('Реальный'), self.directory.create_portfolio('Модель', kind='virtual')
        account = self.directory.create_account('Счёт')
        self.directory.link(p.id, account.id)
        raw = self.path.read_bytes()
        for identity in (None, p.id, v.id, p.id, None):
            self.directory.context(identity)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(rows(self.catalog.db, tables), before)

    def test_cli_crud_context_link_and_stale_error(self):
        def call(*args, code=0):
            with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
                self.assertEqual(main(['--db', str(self.path), *args]), code)
            return json.loads(output.getvalue()) if code == 0 else None
        path = self.root / 'metadata.json'
        path.write_text(json.dumps({'name': 'CLI'}), encoding='utf-8')
        p = call('portfolio-create', str(path), '--apply')
        a = call('account-create', str(path), '--apply')
        self.assertTrue(call('portfolio-link', '--portfolio', p['id'], '--account', a['id'], '--apply')['changed'])
        self.assertEqual(call('portfolio-context', '--portfolio', p['id'])['accounts'][0]['id'], a['id'])
        before = self.path.read_bytes()
        self.assertEqual(len(call('portfolios')), 1)
        self.assertEqual(len(call('accounts')), 1)
        self.assertEqual(before, self.path.read_bytes())
        path.write_text(json.dumps({'name': 'Edited'}), encoding='utf-8')
        call('portfolio-update', p['id'], str(path), '--revision', '1', '--apply')
        call('portfolio-update', p['id'], str(path), '--revision', '1', '--apply', code=1)
        call('portfolio-delete', p['id'], '--revision', '2', '--apply', code=1)
        call('portfolio-unlink', '--portfolio', p['id'], '--account', a['id'], '--apply')
        call('portfolio-delete', p['id'], '--revision', '2', '--apply')
        call('account-delete', a['id'], '--revision', '1', '--apply')
        self.assertEqual(call('portfolios'), [])


class DirectoryMigrationTests(DirectoryFixture, unittest.TestCase):
    def old(self):
        path = self.root / 'v7.sqlite3'
        create_v1(path)
        with Catalog(path) as catalog:
            catalog.migrate(target_version=7)
            catalog.add_instrument('Preserved', kind='equity')
        return path

    def test_v7_open_no_upgrade_and_v8_backup_restore_preserves_all_old_rows(self):
        path = self.old()
        before = path.read_bytes()
        with Catalog(path, create=True) as old:
            self.assertEqual(old.schema_version, 7)
            with self.assertRaises(PortfolioError):
                PortfolioDirectory(old)
        self.assertEqual(path.read_bytes(), before)
        with Catalog(path) as old:
            baseline = old._database_version()
            tables = [r[0] for r in old.db.execute("SELECT name FROM sqlite_master WHERE type='table'") if r[0] != 'schema_migration']
            original = rows(old.db, tables)
            backup = old.migrate()
            self.assertEqual(old.schema_version, 8)
            self.assertEqual(rows(old.db, tables), original)
            self.assertEqual(PortfolioDirectory(old).read().portfolios, ())
            self.assertIsNone(old.migrate())
            self.assertEqual(old.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(old.db.execute('PRAGMA foreign_key_check').fetchall(), [])
        restored = self.root / 'restored.sqlite3'
        shutil.copyfile(backup, restored)
        with Catalog(restored) as old:
            self.assertEqual(old._database_version(), baseline)

    def test_failed_ddl_rolls_back_tables_triggers_version_and_migration_record(self):
        path = self.old()
        with Catalog(path) as old:
            before = old._database_version()
            with patch('capital_observatory.catalog.SCHEMA_V8', (*SCHEMA_V8, 'INVALID DDL')):
                with self.assertRaises(sqlite3.Error):
                    old.migrate()
            self.assertEqual(old._database_version(), before)
            self.assertFalse(old.db.execute("SELECT name FROM sqlite_master WHERE name='portfolio'").fetchall())

    def test_writer_after_backup_requires_retry_without_partial_upgrade(self):
        path = self.old()
        with Catalog(path) as old:
            original = old.backup
            def race():
                backup = original()
                with Catalog(path) as writer:
                    writer.add_instrument('Concurrent')
                return backup
            with patch.object(old, 'backup', side_effect=race):
                with self.assertRaises(CatalogError):
                    old.migrate()
            self.assertEqual(old.schema_version, 7)
            self.assertEqual({i.name for i in old.instruments()}, {'Preserved', 'Concurrent'})
            self.assertIsNotNone(old.migrate())

    def test_missing_domain_trigger_rejected_on_open_without_changes(self):
        with self.catalog.transaction():
            self.catalog.db.execute('DROP TRIGGER ' + V8_TRIGGERS[0])
        before = self.path.read_bytes()
        with self.assertRaises(CatalogError):
            Catalog(self.path)
        self.assertEqual(self.path.read_bytes(), before)


class DirectoryUiTests(DirectoryFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def window(self, catalog=None):
        from PySide6.QtCore import QSettings
        from capital_observatory.ui import CatalogWindow
        window = CatalogWindow(catalog or self.catalog,
                    settings=QSettings(str(self.root / 'ui.ini'), QSettings.Format.IniFormat))
        self.addCleanup(window.close)
        return window

    def test_qt_create_edit_validation_and_archive_forms(self):
        window = self.window()
        panel = window.directory_panel
        panel.open_editor('portfolio')
        editor = panel.editor
        editor.save()
        self.assertTrue(editor.error.text())
        self.assertEqual(self.directory.portfolios(), ())
        editor.fields['name'].setText('Образование')
        editor.fields['horizon_date'].setText('2040-09-01')
        editor.save()
        self.assertEqual(panel.portfolios.rowCount(), 1)
        p = self.directory.portfolios()[0]
        self.assertGreaterEqual(window.portfolio_selector.findData(p.id), 0)
        panel.portfolios.selectRow(0)
        panel.open_selected('portfolio')
        self.assertFalse(panel.editor.fields['kind'].isEnabled())
        panel.editor.fields['name'].setText('Образование детей')
        panel.editor.save()
        panel.portfolios.selectRow(0)
        panel.archive('portfolio')
        self.assertEqual(self.directory.portfolio(p.id).status, 'archived')
        panel.open_editor('account')
        panel.editor.fields['name'].setText('Брокерский счёт')
        panel.editor.save()
        self.assertEqual(panel.accounts.rowCount(), 1)

    def test_qt_nm_filter_context_persistence_and_no_refresh_or_position_leak(self):
        p = self.directory.create_portfolio('Реальный')
        v = self.directory.create_portfolio('Виртуальный', kind='virtual')
        a = self.directory.create_account('Брокер')
        m = self.directory.create_account('Модель', account_type='virtual')
        window = self.window()
        panel = window.directory_panel
        before = self.path.read_bytes()
        with patch.object(window, 'start_refresh') as refresh:
            for identity in (v.id, p.id, None, v.id):
                index = window.portfolio_selector.findData(identity)
                window.portfolio_selector.setCurrentIndex(index)
                self.assertEqual(panel.context_id, identity)
            refresh.assert_not_called()
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(window.tabs.isTabEnabled(window.tabs.indexOf(window.portfolio_panel)))
        self.assertEqual(panel.link_account.count(), 1)
        self.assertEqual(panel.link_account.currentData(), m.id)
        panel.link()
        self.assertEqual(panel.links.rowCount(), 1)
        window.close()
        reopened = self.window()
        self.assertEqual(reopened.current_portfolio_id, v.id)
        reopened.portfolio_selector.setCurrentIndex(reopened.portfolio_selector.findData(p.id))
        self.assertEqual(reopened.directory_panel.link_account.currentData(), a.id)
        reopened.directory_panel.link()
        self.assertEqual(self.directory.context(p.id).accounts, (a,))
        self.assertIsNone(reopened.portfolio_panel.snapshot)
        reopened.portfolio_selector.setCurrentIndex(0)
        self.assertTrue(reopened.tabs.isTabEnabled(reopened.tabs.indexOf(reopened.portfolio_panel)))

    def test_qt_stale_dialog_does_not_overwrite_and_deleted_context_falls_back(self):
        p = self.directory.create_portfolio('A')
        window = self.window()
        panel = window.directory_panel
        window.portfolio_selector.setCurrentIndex(window.portfolio_selector.findData(p.id))
        panel.open_editor('portfolio', p)
        updated = self.directory.update_portfolio(p.id, 1, name='Updated')
        panel.editor.fields['name'].setText('Stale')
        panel.editor.save()
        self.assertTrue(panel.editor.error.text())
        self.assertEqual(self.directory.portfolio(p.id), updated)
        panel.editor.reject()
        self.directory.delete_portfolio(p.id, updated.revision)
        window.reload_context()
        self.assertIsNone(window.current_portfolio_id)
        self.assertEqual(window.settings.value(window.context_key), '')

    def test_qt_old_database_is_not_upgraded_and_settings_are_per_database(self):
        p = self.directory.create_portfolio('A')
        window = self.window()
        window.portfolio_selector.setCurrentIndex(window.portfolio_selector.findData(p.id))
        path = self.root / 'other.sqlite3'
        with Catalog(path, create=True) as other:
            other_window = self.window(other)
            self.assertIsNone(other_window.current_portfolio_id)
            other_window.close()
        path = self.root / 'old.sqlite3'
        create_v1(path)
        with Catalog(path) as old:
            old.migrate(target_version=7)
        before = path.read_bytes()
        with Catalog(path) as old:
            old_window = self.window(old)
            self.assertFalse(old_window.portfolio_selector.isEnabled())
            self.assertIsNone(old_window.directory_panel)
            old_window.close()
        self.assertEqual(path.read_bytes(), before)
