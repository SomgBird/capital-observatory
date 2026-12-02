"""Exact numeric boundary for the legacy transition format."""
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, Inexact, Rounded, localcontext
from functools import wraps
from dataclasses import fields, is_dataclass
import re


def today_moscow():
    return datetime.now(timezone(timedelta(hours=3))).date()


def currency_code(value):
    code = (value or '').upper()
    return 'RUB' if code in ('RUB', 'SUR', 'RUR') else code


def valid_number(value, low=0, high=10**15):
    return (isinstance(value, (int, Decimal)) and not isinstance(value, bool)
            and (not isinstance(value, Decimal) or value.is_finite())
            and low <= value <= high)


def exact_context(function):
    """Budget precision from input digit spans; never inherit caller rounding.

    Formulas have fewer than 20 multiplied input factors. Include exponent
    distance and summation length, so even small cash differences survive.
    Only division by powers of ten and integer quotient/remainder are used.
    """
    @wraps(function)
    def call(*args, **kwargs):
        def convert(value):
            if isinstance(value, dict):
                return {key: convert(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return type(value)(convert(item) for item in value)
            if isinstance(value, float):
                raise ValueError('Используйте Decimal или int, а не float.')
            return Decimal(value) if isinstance(value, int) and not isinstance(value, bool) else value
        args, kwargs = convert(args), convert(kwargs)
        def spans(value):
            if is_dataclass(value) and not isinstance(value, type):
                return [s for field in fields(value) for s in spans(getattr(value, field.name))]
            if isinstance(value, dict):
                return [s for item in value.values() for s in spans(item)]
            if isinstance(value, (tuple, list)):
                return [s for item in value for s in spans(item)]
            if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
                number = Decimal(value)
                if number.is_finite():
                    if len(number.as_tuple().digits) > 120 or abs(number.as_tuple().exponent) > 120:
                        raise ValueError('Число превышает поддерживаемую точность (120 цифр/масштаб).')
                    return [len(number.as_tuple().digits) + abs(number.as_tuple().exponent)]
            return []
        sizes = spans(args) + spans(kwargs)
        precision = max(80, 20 * max(sizes, default=1) + len(str(len(sizes))) + 10)
        with localcontext(Context(prec=precision)) as context:
            context.traps[Inexact] = True
            context.traps[Rounded] = True
            return function(*args, **kwargs)
    return call


def validate_fx(fx):
    if not isinstance(fx, dict) or not isinstance(fx.get('rates', {}), dict):
        raise ValueError('Некорректный кэш валютных курсов.')
    for code, rate in fx.get('rates', {}).items():
        if not isinstance(code, str) or not re.fullmatch('[A-Z]{3}', code) or not valid_number(rate) or rate <= 0:
            raise ValueError('Некорректный курс валюты: ' + str(code))
    for key in ('date', 'checked_date'):
        if key in fx:
            try:
                datetime.strptime(fx[key], '%Y-%m-%d')
            except (ValueError, TypeError):
                raise ValueError('Некорректная дата валютных курсов.') from None
    return fx
