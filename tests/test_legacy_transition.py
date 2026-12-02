"""S1.0 regressions: synthetic snapshots/workbooks, no legacy installation."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
from datetime import date
from decimal import Decimal as D, localcontext
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape
from zipfile import ZipFile

from capital_observatory.legacy import core, storage
from capital_observatory.__main__ import main


FIXTURE = Path(__file__).parent / 'fixtures/portfolio_transition.json'
DAY = date(2026, 12, 2)


def sample():
    return storage.load(FIXTURE)


def fx():
    return {'rates': {'USD': D(80), 'EUR': D(90), 'CNY': D(11)},
            'date': DAY.isoformat(), 'checked_date': DAY.isoformat()}


def workbook(path, *, shared=False, edits=None):
    """Tiny OOXML fixture generated from public synthetic cells, never a user's XLSX."""
    cells = {'B2': 'ТИКЕР', 'C2': 'Доля в классе', 'A3': 'Акции', 'C3': '1',
             'B4': 'AAA', 'C4': '0.5', 'I4': '2', 'B5': 'BBB', 'C5': '0.5',
             'I5': '1', 'J47': '1000'}
    cells.update(edits or {})
    strings, rows = [], {}
    for ref, value in cells.items():
        if value is None:
            continue
        if ref[0] in 'AB' or ref == 'C2':
            if shared:
                index = len(strings)
                strings.append(f'<si><r><t>{escape(value)}</t></r></si>')
                cell = f'<c r="{ref}" t="s"><v>{index}</v></c>'
            else:
                cell = f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
        else:
            cell = f'<c r="{ref}"><v>{escape(value)}</v></c>'
        row = ''.join(c for c in ref if c.isdigit())
        rows.setdefault(int(row), []).append(cell)
    ns = storage.NS['m']
    with ZipFile(path, 'w') as archive:
        archive.writestr('xl/worksheets/sheet1.xml', f'<worksheet xmlns="{ns}"><sheetData>' +
                         ''.join(f'<row r="{r}">{"".join(rows[r])}</row>' for r in sorted(rows)) +
                         '</sheetData></worksheet>')
        if shared:
            archive.writestr('xl/sharedStrings.xml', f'<sst xmlns="{ns}">' + ''.join(strings) + '</sst>')


class LegacyCoreTests(unittest.TestCase):
    def test_original_baseline_and_no_mutation(self):
        data = sample()
        before = deepcopy(data)
        self.assertEqual(core.calculate(data)[2:], ([200, 50], 250))
        self.assertEqual(core.rebalance(data, 1000), ([4, 11], D(50)))
        self.assertEqual(data, before)

    def test_frozen_original_float_vectors_with_approved_tolerance(self):
        cases = json.loads((FIXTURE.parent / 'legacy_rebalance_vectors.json').read_text(encoding='utf-8'), parse_float=D)
        self.assertEqual(len(cases), 100)
        for case in cases:
            data = sample()
            for index, asset in enumerate(data['assets']):
                asset['lots'] = case['lots'][index]
                data['quotes'][asset['ticker']]['price'] = case['prices'][index]
            counts, cash = core.rebalance(data, case['budget'])
            self.assertEqual(counts, case['buys'])
            tolerance = max(D('0.01'), abs(core.calculate(data)[3] + case['budget']) * D('1e-12'))
            self.assertLessEqual(abs(cash - case['remaining']), tolerance)

    def test_bond_dirty_price_and_lot_units(self):
        asset = {'group': 'Облигации — ОФЗ'}
        quote = {'lot': 1, 'price': 93, 'face': 1000, 'accrued': 24, 'currency': 'SUR'}
        self.assertEqual(core.lot_cost(asset, quote) * 10, 9540)
        self.assertEqual(core.lot_cost(asset, dict(quote, accrued=0)), 930)
        quote.update(price=90, lot=2, accrued=D('12.5'))
        self.assertEqual(core.lot_cost(asset, quote), 1825)
        for key, value in [('face', 0), ('accrued', None), ('lot', D('1.5'))]:
            self.assertIsNone(core.lot_cost(asset, dict(quote, **{key: value})))

    def test_face_and_accrued_currencies_are_independent(self):
        asset = {'group': 'Облигации — Замещающие'}
        quote = {'price': 95, 'face': 100, 'lot': 2, 'accrued': 12,
                 'currency': 'USD', 'face_currency': 'USD', 'accrued_currency': 'RUB'}
        self.assertEqual(core.lot_cost(asset, quote, fx()), 2 * (95 * 80 + 12))
        self.assertEqual(core.lot_cost(asset, dict(quote, accrued_currency='EUR'), fx()), 2 * (95 * 80 + 12 * 90))
        del quote['accrued_currency']
        self.assertIsNone(core.lot_cost(asset, quote, fx()))
        self.assertEqual(core.lot_cost({'group': 'Акции'}, {'price': 10, 'lot': 5, 'currency': 'CNY'}, fx()), 550)

    def test_stale_fx_guard_is_pure_and_clock_is_explicit(self):
        data = sample()
        data['quotes']['AAA']['currency'] = 'USD'
        data['fx'] = fx()
        self.assertEqual(core.calculate(data)[3], 16050)
        counts, remaining = core.rebalance(data, 10000, on_date=DAY)
        self.assertEqual(sum(c*n for c, n in zip(core.calculate(data)[1], counts)) + remaining, 10000)
        data['fx']['checked_date'] = '2000-01-01'
        with self.assertRaisesRegex(ValueError, 'курсы ЦБ'):
            core.rebalance(data, 10000, on_date=DAY)
        self.assertEqual(core.calculate(data)[3], 16050)
        self.assertFalse(hasattr(core, 'fetch_fx'))

    def test_missing_prices_are_not_zero_and_block_held_positions(self):
        data = sample()
        del data['quotes']['AAA']
        self.assertEqual(core.calculate(data)[2:], ([None, D(50)], D(50)))
        with self.assertRaisesRegex(ValueError, 'Нет оценки'):
            core.rebalance(data, 100)
        data['assets'][0]['lots'] = 0
        with self.assertRaisesRegex(ValueError, 'Нет рублёвой стоимости'):
            core.rebalance(data, 100)

    def test_invalid_targets_and_budgets(self):
        for field in ('groups', 'assets'):
            data = sample()
            data[field][0]['target'] = 40
            with self.assertRaisesRegex(ValueError, '100%'):
                core.rebalance(data, 100)
        for amount in (-1, D('NaN'), D('Infinity'), True, 0.1):
            with self.assertRaises(ValueError):
                core.rebalance(sample(), amount)

    def test_zero_budget_cannot_buy_tiny_lot_regression(self):
        data = sample()
        data['assets'][0]['lots'], data['assets'][1]['lots'] = 1, 0
        data['quotes']['AAA'].update(price=100, lot=1)
        data['quotes']['BBB'].update(price=D('0.000000001'), lot=1)
        self.assertEqual(core.rebalance(data, 0), ([0, 0], D(0)))

    def test_cash_one_decimal_unit_short_never_buys(self):
        data = sample()
        data['assets'] = [dict(data['assets'][0], lots=0, target=100)]
        data['quotes'] = {'AAA': {'price': D('0.100000000000000000001'), 'lot': 1, 'currency': 'RUB'}}
        self.assertEqual(core.rebalance(data, D('0.1')), ([0], D('0.1')))
        self.assertEqual(core.rebalance(data, D('0.100000000000000000001')), ([1], D(0)))

    def test_precision_and_caller_context_do_not_change_result(self):
        data = sample()
        data['quotes']['AAA']['price'] = D('10.12345678901234567890123456789')
        expected = D('202.46913578024691357802469135780')
        with localcontext() as context:
            context.prec = 3
            self.assertEqual(core.calculate(data)[2][0], expected)
            self.assertEqual(core.rebalance(sample(), 1000), ([4, 11], 50))

    def test_batched_planner_matches_independent_fraction_oracle(self):
        rng = random.Random(1234)
        for _ in range(150):
            data = sample()
            for asset in data['assets']:
                asset['lots'] = rng.randrange(30)
                data['quotes'][asset['ticker']]['price'] = D(rng.randrange(1, 300)) / 10
            budget = rng.randrange(1000)
            costs = [Fraction(data['quotes'][a['ticker']]['price']) * data['quotes'][a['ticker']]['lot'] for a in data['assets']]
            values = [cost * a['lots'] for cost, a in zip(costs, data['assets'])]
            targets = [(sum(values) + budget) * Fraction(a['target'], 100) for a in data['assets']]
            expected, cash = [0, 0], Fraction(budget)
            while True:
                options = [(2 * (targets[i] - values[i] - expected[i]*c)*c - c*c, i) for i, c in enumerate(costs) if c <= cash]
                if not options or max(options)[0] <= 0:
                    break
                _, index = max(options)
                expected[index] += 1
                cash -= costs[index]
            actual, remaining = core.rebalance(data, budget)
            self.assertEqual(actual, expected)
            self.assertEqual(Fraction(remaining), cash)
            self.assertGreaterEqual(remaining, 0)


class LegacyInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_synthetic_workbook_matches_json_and_never_writes(self):
        for shared in (False, True):
            path = self.root / 'synthetic.xlsx'
            workbook(path, shared=shared)
            before = path.read_bytes()
            imported = storage.import_book(path)
            for key in ('groups', 'assets', 'deposit'):
                self.assertEqual(imported[key], sample()[key])
            self.assertEqual(imported['quotes'], {})
            self.assertEqual(path.read_bytes(), before)

    def test_workbook_invalid_rows_do_not_silently_disappear(self):
        for edits in ({'I4': 'bad'}, {'C4': 'bad'}, {'I4': '1.5'}, {'I4': None},
                      {'C4': None}, {'B5': 'AAA'}, {'B2': 'wrong'}, {'I4': '-1'}):
            path = self.root / 'invalid.xlsx'
            workbook(path, edits=edits)
            with self.assertRaises((ValueError, ArithmeticError)):
                storage.import_book(path)

    def test_workbook_rows_after_974_are_not_truncated(self):
        path = self.root / 'large.xlsx'
        workbook(path, edits={'B1001': 'CCC', 'C1001': '0', 'I1001': '1'})
        self.assertEqual(len(storage.import_book(path)['assets']), 3)

    def test_workbook_decimal_targets_and_missing_budget(self):
        path = self.root / 'exact.xlsx'
        workbook(path, edits={'C4': '0.123456789012345678901234567890123', 'J47': None})
        result = storage.import_book(path)
        self.assertEqual(result['assets'][0]['target'], D('12.3456789012345678901234567890123'))
        self.assertNotIn('deposit', result)

    def test_json_exact_decimal_bom_and_no_default_path(self):
        path = self.root / 'snapshot.json'
        path.write_text(FIXTURE.read_text(encoding='utf-8').replace('"price": 10,', '"price": 10.123456789012345678901,'), encoding='utf-8-sig')
        before = path.read_bytes()
        self.assertEqual(storage.load(path)['quotes']['AAA']['price'], D('10.123456789012345678901'))
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(FileNotFoundError):
            storage.load(self.root / 'missing.json')
        with self.assertRaises(TypeError):
            storage.load()
        self.assertFalse(hasattr(storage, 'save'))
        data = sample()
        data['assets'][0]['lots'] = D('1000000000000000')
        with localcontext() as context:
            context.prec = 3
            self.assertEqual(storage.validate(data)['assets'][0]['lots'], D('1000000000000000'))

    def test_validation_rejects_malformed_cache(self):
        for key, value in [('groups', [None]), ('assets', [123]), ('quotes', {'AAA': {'price': 'broken'}}),
                           ('dividends', []), ('fx', {'rates': {'USD': D('NaN')}})]:
            data = sample()
            data[key] = value
            with self.assertRaises(ValueError):
                storage.validate(data)

    def test_json_nonfinite_is_rejected(self):
        path = self.root / 'invalid.json'
        for value in ('NaN', 'Infinity', '-Infinity'):
            path.write_text(FIXTURE.read_text(encoding='utf-8').replace('"price": 10,', '"price": ' + value + ','), encoding='utf-8')
            with self.assertRaises(ValueError):
                storage.load(path)

    def test_cli_preview_does_not_open_or_create_database(self):
        for source in (FIXTURE, self.root / 'synthetic.xlsx'):
            if source.suffix == '.xlsx':
                workbook(source)
            before = source.read_bytes()
            output = io.StringIO()
            with patch('capital_observatory.__main__.Catalog', side_effect=AssertionError('DB must not open')), redirect_stdout(output):
                self.assertEqual(main(['--db', str(self.root / 'absent.sqlite3'), 'legacy-preview', str(source)]), 0)
            self.assertEqual(json.loads(output.getvalue())['assets'], 2)
            self.assertEqual(source.read_bytes(), before)
            self.assertFalse((self.root / 'absent.sqlite3').exists())

    def test_cli_invalid_workbook_or_json_reports_error_without_traceback(self):
        for name, content in [('bad.xlsx', b'not a zip'), ('bad.json', b'{'),
                              ('missing.xlsx', None)]:
            path = self.root / name
            if content is not None:
                path.write_bytes(content)
            output = io.StringIO()
            with redirect_stderr(output):
                self.assertEqual(main(['legacy-preview', str(path)]), 1)
            self.assertIn('Ошибка:', output.getvalue())
            self.assertNotIn('Traceback', output.getvalue())

    def test_explicit_path_is_independent_of_cwd(self):
        original = Path.cwd()
        try:
            os.chdir(self.root)
            self.assertEqual(storage.load(FIXTURE.resolve() if FIXTURE.is_absolute() else Path(__file__).resolve().parent / 'fixtures/portfolio_transition.json')['assets'], sample()['assets'])
        finally:
            os.chdir(original)

