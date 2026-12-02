"""Legacy buy-only squared-deviation baseline, ported to exact Decimal.

No I/O or implicit FX refresh. Caller supplies a fixed snapshot. S1.1 can
explicitly allow stale FX after exposing snapshot warnings to the user.
"""
from decimal import Decimal
from .common import today_moscow, currency_code, valid_number, exact_context
from .storage import validate

METHOD_VERSION = 'legacy-squared-deviation-decimal-v1'


def ceil_ratio(numerator, denominator):
    quotient, remainder = divmod(numerator, denominator)
    return int(quotient) + bool(remainder)


def category(group):
    return group.split(' — ')[0]


def accrued_currency(q):
    # Legacy foreign quotes lack settlement currency: refresh rather than guess.
    code = q.get('accrued_currency') or q.get('settlement_currency')
    if not code and currency_code(q.get('currency')) == 'RUB':
        code = 'RUB'
    return currency_code(code)


def required_currencies(data):
    result = set()
    for asset in data['assets']:
        q = data['quotes'].get(asset['ticker'], {})
        codes = [q.get('currency')]
        if category(asset['group']) == 'Облигации':
            codes = [q.get('face_currency') or q.get('currency')]
            codes.append(accrued_currency(q))
        result.update(currency_code(c) for c in codes if c and currency_code(c) != 'RUB')
    return result


def fx_needs_refresh(data, on_date=None):
    needed = required_currencies(data)
    fx = data.get('fx', {})
    return bool(needed and (fx.get('checked_date') != (on_date or today_moscow()).isoformat() or
                           any(rub_rate(code, fx) is None for code in needed)))


def rub_rate(currency, fx=None):
    code = currency_code(currency)
    if code == 'RUB':
        return Decimal(1)
    rate = (fx or {}).get('rates', {}).get(code)
    return rate if valid_number(rate) and rate > 0 else None


@exact_context
def lot_cost(asset, q, fx=None):
    """Return one lot's RUB cost, or None when valuation is incomplete."""
    if not q:
        return None
    if not valid_number(q.get('price')) or not q['price'] or (not valid_number(q.get('lot'), 1) or q['lot'] % 1):
        return None
    if category(asset['group']) == 'Облигации':
        face_rate = rub_rate(q.get('face_currency') or q.get('currency'), fx)
        accrued_rate = rub_rate(accrued_currency(q), fx)
        if (face_rate is None or accrued_rate is None
                or not valid_number(q.get('face')) or not q['face']
                or not valid_number(q.get('accrued'))):
            return None
        principal = q['price'] * q['face'] / 100 * face_rate
        interest = q['accrued'] * accrued_rate
        return q['lot'] * (principal + interest)
    rate = rub_rate(q.get('currency'), fx)
    return q['lot'] * q['price'] * rate if rate is not None else None


@exact_context
def calculate(data):
    """Calculate targets, lot costs, position values and the priced subtotal."""
    validate(data)
    group_targets = {group['name']: group['target'] / 100 for group in data['groups']}
    costs = [
        lot_cost(asset, data['quotes'].get(asset['ticker']), data.get('fx'))
        for asset in data['assets']
    ]
    values = [
        cost * asset['lots'] if cost is not None else None
        for asset, cost in zip(data['assets'], costs)
    ]
    total = sum(value for value in values if value is not None)
    return group_targets, costs, values, total


@exact_context
def target_errors(data):
    """The dashboard and purchase planner must use the same target rules."""
    errors = []
    if abs(sum(g['target'] for g in data['groups']) - 100) > Decimal('0.01'):
        errors.append('Сумма целевых долей классов должна быть равна 100%.')
    for group in data['groups']:
        total = sum(a['target'] for a in data['assets'] if a['group'] == group['name'])
        if abs(total - 100) > Decimal('0.01'):
            errors.append(f'Доли активов в классе «{group["name"]}» должны составлять 100%.')
    return errors


@exact_context
def rebalance(data, deposit, *, on_date=None, allow_stale_fx=False):
    """Allocate a deposit into whole lots without modifying the portfolio."""
    validate(data)
    if not valid_number(deposit):
        raise ValueError('Введите неотрицательную конечную сумму.')
    if not allow_stale_fx and fx_needs_refresh(data, on_date):
        raise ValueError('Обновите валютные курсы ЦБ перед расчётом покупок: ' + ', '.join(sorted(required_currencies(data))))
    groups, costs, values, total = calculate(data)
    if any(value is None and asset['lots'] > 0 for asset, value in zip(data['assets'], values)):
        raise ValueError('Нет оценки некоторых имеющихся позиций. Обновите данные перед расчётом.')
    issues = target_errors(data)
    if issues:
        raise ValueError(issues[0])
    unavailable = [
        asset['ticker'] for asset, cost in zip(data['assets'], costs)
        if cost is None and groups[asset['group']] * asset['target'] > 0
    ]
    if unavailable:
        raise ValueError('Нет рублёвой стоимости лота целевых активов: ' + ', '.join(unavailable) + '.\nОбновите котировки и валютные курсы. Проверьте наличие номинала, НКД и валюты расчётов.')
    result = [0] * len(costs)
    remaining = deposit
    # Each purchase must reduce squared deviations from desired final values.
    targets = [
        (total + deposit) * groups[asset['group']] * asset['target'] / 100
        for asset in data['assets']
    ]
    while True:
        options = [
            (2 * (targets[i] - (values[i] or 0) - result[i] * cost) * cost - cost * cost, i)
            for i, cost in enumerate(costs) if cost and cost <= remaining
        ]
        if not options:
            break
        gain, i = max(options)
        if gain <= 0:
            break
        # Batch consecutive lots until another instrument has a larger marginal gain.
        cost = costs[i]
        other = max((g for g, j in options if j != i), default=0)
        affordable = int(remaining // cost)
        until_next = ceil_ratio(gain - max(0, other), 2 * cost * cost)
        count = max(1, min(affordable, until_next))
        result[i] += count
        remaining -= cost * count
    if remaining < 0:
        raise ArithmeticError('Недопустимый перерасход.')
    return result, remaining


