"""Selected legacy validation and read-only JSON/XLSX import; never persists positions."""
import json
import re
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile
import xml.etree.ElementTree as ET

from .common import valid_number, validate_fx

NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def validate(data):
    if not isinstance(data, dict) or not all(isinstance(data.get(k), t) for k, t in [('groups', list), ('assets', list), ('quotes', dict)]):
        raise ValueError('Неверный формат файла портфеля.')
    names = set()
    for group in data['groups']:
        if not isinstance(group, dict) or not isinstance(group.get('name'), str):
            raise ValueError('Некорректный класс активов.')
        name = group.get('name', '').strip()
        if not name or name != group['name'] or name in names or not valid_number(group.get('target'), 0, 100):
            raise ValueError('Проверьте названия и доли классов.')
        names.add(name)
    tickers = set()
    for asset in data['assets']:
        if not isinstance(asset, dict) or not isinstance(asset.get('ticker'), str):
            raise ValueError('Некорректная позиция портфеля.')
        ticker = asset.get('ticker', '')
        if not re.fullmatch(r'[A-Z0-9_.-]{1,40}', ticker) or ticker in tickers:
            raise ValueError('Некорректный или повторяющийся тикер: ' + str(ticker))
        if asset.get('group') not in names or not valid_number(asset.get('lots'), 0) or asset['lots'] != int(asset['lots']) or not valid_number(asset.get('target'), 0, 100):
            raise ValueError('Проверьте класс, количество лотов и долю: ' + ticker)
        tickers.add(ticker)
    if not valid_number(data.get('deposit', 0), 0):
        raise ValueError('Некорректная сумма пополнения.')
    if not isinstance(data.get('dividends', {}), dict):
        raise ValueError('Некорректный кэш дивидендов.')
    for dividend in data.get('dividends', {}).values():
        if not isinstance(dividend, dict):
            raise ValueError('Некорректная запись дивидендов.')
        if dividend.get('value') is not None and not valid_number(dividend['value']):
            raise ValueError('Некорректное значение дивиденда.')
    # Cached network data may be incomplete, but numeric fields must remain safe.
    for q in data['quotes'].values():
        if not isinstance(q, dict):
            raise ValueError('Некорректный кэш котировок.')
        for key in ('name', 'currency', 'updated', 'board', 'price_source', 'face_currency', 'settlement_currency', 'accrued_currency'):
            if key in q and not isinstance(q[key], str):
                raise ValueError('Некорректное поле котировки: ' + key)
        for key in ('price', 'lot', 'face', 'accrued', 'coupon', 'couponpercent', 'yield'):
            if q.get(key) is not None and not valid_number(q[key], -10**15, 10**15):
                raise ValueError('Некорректное значение котировки: ' + key)
    validate_fx(data.get('fx', {}))
    return data


def load(path):
    """Require an explicit file; missing data is an error, not a demo portfolio."""
    def invalid_constant(value):
        raise ValueError('Некорректное число JSON: ' + value)
    return validate(json.loads(Path(path).read_text(encoding='utf-8-sig'),
                               parse_float=Decimal, parse_constant=invalid_constant))


def percent(value):
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError('Некорректная доля.')
    sign, digits, exponent = number.as_tuple()
    return Decimal((sign, digits, exponent + 2))


def import_book(path):
    with ZipFile(path) as z:
        strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            strings = [''.join(t.text or '' for t in x.findall('.//m:t', NS)) for x in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        # The supplied current sheet is first; reject unrelated workbooks.
        root = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
        cells = {}
        for c in root.findall('.//m:sheetData/m:row/m:c', NS):
            ref = c.get('r')
            if not ref or not re.fullmatch(r'[A-Z]+[1-9][0-9]*', ref) or ref in cells:
                raise ValueError('Некорректная или повторная ссылка ячейки.')
            v = c.find('m:v', NS)
            inline = c.find('m:is', NS)
            value = v.text if v is not None else (''.join(t.text or '' for t in inline.findall('.//m:t', NS)) if inline is not None else None)
            if c.get('t') == 's' and value is not None:
                try:
                    index = int(value)
                    if index < 0:
                        raise ValueError()
                    value = strings[index]
                except (ValueError, IndexError):
                    raise ValueError('Некорректный индекс sharedStrings.') from None
            cells[ref] = value
        if cells.get('B2') != 'ТИКЕР' or cells.get('C2') != 'Доля в классе':
            raise ValueError('Формат первого листа не соответствует исходной таблице портфеля.')
        groups, assets, current = [], [], None
        row_numbers = sorted({int(re.search(r'\d+$', key).group()) for key in cells})
        for row in row_numbers:
            if row < 3:
                continue
            a, b, c, qty = (cells.get(f'{col}{row}') for col in 'ABCI')
            if a in ('Биржевые товары', 'Облигации', 'Акции', 'Денежный рынок') and c is not None and qty is None:
                current = (a + (' — ' + b if b else ''))
                groups.append({'name': current, 'target': percent(c)})
            elif b and (c is not None or qty is not None) and (current is None or c is None or qty is None):
                raise ValueError(f'Неполная позиция в строке {row}.')
            elif current and b and c is not None and qty is not None:
                try:
                    assets.append({'ticker': b.strip().upper(), 'group': current, 'target': percent(c), 'lots': Decimal(qty)})
                except (ValueError, ArithmeticError):
                    raise ValueError(f'Некорректная позиция в строке {row}.') from None
        if not assets: raise ValueError('Позиции не найдены.')
        result = {'groups': groups, 'assets': assets, 'quotes': {}}
        if cells.get('J47') is not None:
            result['deposit'] = Decimal(cells['J47'])
        return validate(result)
