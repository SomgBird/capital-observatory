"""S1.1 read-only positions and plans over an explicit local market snapshot."""
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone, UTC
from decimal import Context, Decimal, localcontext

from capital_observatory.catalog import CatalogError
from capital_observatory.legacy import core, storage
from capital_observatory.legacy.common import exact_context, valid_number
from capital_observatory.market_data import MarketStore
from capital_observatory.market_results import MarketResults
from capital_observatory.source_routing import RouteRequest, RoutingError


@dataclass(frozen=True)
class PositionBinding:
    ticker: str
    listing_id: str
    position_lot_size: Decimal
    # None means current source policy. An explicit source reads its local cache
    # without claiming a validated provider receipt or changing global settings.
    source_id: str | None = None


@dataclass(frozen=True)
class PositionView:
    ticker: str
    group: str
    target: Decimal
    listing_id: str | None
    lots: int
    quantity: Decimal | None
    lot_cost: Decimal | None
    value: Decimal | None
    quote: tuple
    selected_source_id: str | None
    actual_source_id: str | None
    policy_version: int | None
    run_id: str | None
    checked_at: str | None
    fallback_reason: str | None
    evidence: tuple
    warnings: tuple[str, ...]
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class PortfolioView:
    valued_at: datetime
    groups: tuple
    positions: tuple[PositionView, ...]
    fx_rates: tuple
    known_value: Decimal
    complete: bool
    warnings: tuple[str, ...]
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class PurchasePlan:
    method: str
    valued_at: datetime
    budget: Decimal
    counts: tuple[int, ...]
    remaining: Decimal
    before_values: tuple
    after_values: tuple
    before_weights: tuple
    after_weights: tuple
    target_weights: tuple
    warnings: tuple[str, ...]


def weight(value, total):
    # Presentation ratios only: 34 significant digits; money stays exact.
    if value is None or not total:
        return None
    with localcontext(Context(prec=34)):
        return value / total * 100


@exact_context
def target_weight(group_target, asset_target):
    return group_target * asset_target / 100


def load_positions(path):
    return storage.import_book(path) if str(path).lower().endswith('.xlsx') else storage.load(path)


@exact_context
def _position_value(asset, quote, rates):
    cost = core.lot_cost(asset, quote, {'rates': rates})
    return cost, cost * asset['lots'] if cost is not None else None


@exact_context
def _sum_values(values):
    return sum(values, Decimal(0))


class PortfolioMarketService:
    def __init__(self, catalog, registry=None, *, clock=None):
        self.catalog, self.registry = catalog, registry
        self.clock = clock or (lambda: datetime.now(UTC))
        self.store = MarketStore(catalog, clock=self.clock)

    def _revision(self):
        db = self.catalog.db
        return db.execute('PRAGMA data_version').fetchone()[0], db.total_changes

    def read(self, data, bindings, *, fx_sources=None):
        """No implicit ticker matching, legacy quotes, writes, or network calls."""
        storage.validate(data)
        data = deepcopy(data)
        bindings, fx_sources = tuple(bindings), dict(fx_sources or {})
        tickers = {a['ticker'] for a in data['assets']}
        if (any(not isinstance(b, PositionBinding) for b in bindings)
                or len({b.ticker for b in bindings}) != len(bindings)
                or any(b.ticker not in tickers for b in bindings)):
            raise CatalogError('Mapping содержит повтор или неизвестную позицию')
        now = self.clock()
        if now.tzinfo is None:
            raise CatalogError('Для оценки нужно время со смещением UTC')
        for _ in range(3):
            revision = self._revision()
            result = self._read(data, bindings, fx_sources, now)
            if revision == self._revision():
                return result
        raise CatalogError('Рынок изменился во время чтения; повторите оценку')

    @exact_context
    def _read(self, data, bindings, fx_sources, now):
        listings = {l.id: l for l in self.catalog.listings()}
        instruments = {i.id: i for i in self.catalog.instruments()}
        sources = {s.id for s in self.store.sources()}
        bindings = {b.ticker: b for b in bindings}
        day = now.astimezone(timezone(timedelta(hours=3))).date()
        latest, fx_rows = self.store.latest(), self.store.fx_rates(as_of=day)
        results = (MarketResults(self.catalog, self.registry, clock=lambda: now)
                   if self.catalog.schema_version >= 5 else None)
        selections, rates, fx_evidence = {}, {}, {}

        def select(request):
            if request not in selections:
                if results is None:
                    raise CatalogError('Для чтения по политике нужна схема v5; выберите явный локальный источник')
                selections[request] = results.read(request)
            return selections[request]

        def fx(code, warnings):
            if code == 'RUB':
                return Decimal(1)
            if code not in rates:
                chosen = fx_sources.get(code)
                if chosen is not None:
                    if chosen not in sources:
                        raise CatalogError('Неизвестный локальный источник FX')
                    rows = [asdict(r.fx) for r in fx_rows if r.source_id == chosen
                            and r.fx.base_currency == code and r.fx.quote_currency == 'RUB']
                    messages = ['FX: явный локальный кэш; выбор вне политики источников']
                    provenance = {}
                else:
                    try:
                        s = select(RouteRequest('fx', code + '/RUB', 'fx', 'quote_per_base', 'RUB', 'official_rate'))
                        chosen = s.actual_source_id
                        rows = [r['fx'] for r in s.observations]
                        messages = list(s.warnings)
                        provenance = dict(selected_source_id=s.selected_source_id, policy_version=s.configuration_version,
                                          run_id=s.run_id, checked_at=s.checked_at, fallback_reason=s.fallback_reason)
                        if s.fallback_reason:
                            messages.append('FX: резервный источник ' + s.fallback_reason)
                    except RoutingError as exc:
                        rows, messages = [], [str(exc)]
                        provenance = {}
                rows = [r for r in rows if str(r['rate_date']) <= day.isoformat()]
                row = max(rows, key=lambda r: str(r['rate_date']), default=None)
                if row and row.get('retrieved_at') and datetime.fromisoformat(str(row['retrieved_at'])) > now:
                    messages.append('FX: время получения из будущего')
                    row = None
                rates[code] = Decimal(row['rate']) if row else None
                if row:
                    if str(row['rate_date']) < day.isoformat():
                        messages.append('FX: старый курс ' + code + ' от ' + str(row['rate_date']))
                    if row['quality'] != 'verified':
                        messages.append('FX: качество ' + row['quality'])
                    fx_evidence[code] = (('dataset', 'fx'), ('source_id', chosen), *tuple(provenance.items()), *tuple(row.items()))
                else:
                    messages.append('Нет сохранённого FX ' + code + '/RUB')
                    fx_evidence[code] = ()
                fx_messages[code] = messages
            warnings.extend(fx_messages[code])
            return rates[code]

        fx_messages = {}
        positions = []
        seen_instruments = set()
        for asset in data['assets']:
            binding = bindings.get(asset['ticker'])
            warnings, blockers, evidence, q = [], [], [], {}
            listing = listings.get(binding.listing_id) if binding else None
            selected = actual = version = run = checked = fallback = None
            quantity = cost = value = None
            if listing is None:
                blockers.append('Нужно явное сопоставление с листингом каталога')
            else:
                instrument = instruments[listing.instrument_id]
                if instrument.id in seen_instruments:
                    raise CatalogError('Один инструмент сопоставлен нескольким позициям: возможен двойной учёт')
                seen_instruments.add(instrument.id)
                multiplier = binding.position_lot_size
                if not valid_number(multiplier, 1) or multiplier % 1:
                    raise CatalogError('Подтвердите целый положительный размер исходного лота')
                quantity = asset['lots'] * multiplier
                bond = instrument.kind == 'bond'
                if instrument.kind not in {'equity', 'fund', 'bond'}:
                    blockers.append('Тип инструмента неизвестен или пока не поддержан для оценки')
                elif bond != (core.category(asset['group']) == 'Облигации'):
                    blockers.append('Тип каталога противоречит классу позиции')
                if binding.source_id is not None:
                    if binding.source_id not in sources:
                        raise CatalogError('Неизвестный локальный источник котировок')
                    actual = binding.source_id
                    facts = [asdict(r.quote) for r in latest if r.source_id == actual and r.quote.listing_id == listing.id]
                    warnings.append('Явный локальный кэш; выбор вне политики источников')
                else:
                    try:
                        s = select(RouteRequest('listing', listing.id, 'latest',
                                                'percent_of_face' if bond else 'currency_per_security',
                                                '' if bond else (listing.trading_currency or ''), 'snapshot'))
                        selected, actual, version = s.selected_source_id, s.actual_source_id, s.configuration_version
                        run, checked, fallback = s.run_id, s.checked_at, s.fallback_reason
                        facts = [r['quote'] for r in s.observations]
                        warnings.extend(s.warnings)
                        if fallback:
                            warnings.append('Резервный источник: ' + fallback)
                    except RoutingError as exc:
                        facts = []
                        blockers.append(str(exc))
                fields = {f['field']: f for f in facts}

                def field(name, unit, expected_currency=None):
                    f = fields.get(name)
                    if not f or f['value'] is None:
                        blockers.append('Нет значения: ' + name)
                        return None
                    evidence.append(tuple(f.items()))
                    if f['unit'] != unit or (expected_currency is not None and f['currency'] != expected_currency):
                        blockers.append('Неизвестные/несовместимые единицы или валюта: ' + name)
                        return None
                    observed, market_day = f.get('observed_at'), f.get('market_date')
                    if f.get('retrieved_at') and datetime.fromisoformat(str(f['retrieved_at'])) > now:
                        blockers.append('Время получения из будущего: ' + name)
                    if observed and datetime.fromisoformat(str(observed)) > now:
                        blockers.append('Наблюдение из будущего: ' + name)
                    if market_day and str(market_day) > day.isoformat():
                        blockers.append('Рыночная дата из будущего: ' + name)
                    if observed:
                        if now - datetime.fromisoformat(str(observed)) >= timedelta(hours=24):
                            warnings.append('Старое наблюдение: ' + name)
                    elif market_day:
                        if str(market_day) < day.isoformat():
                            warnings.append('Старая рыночная дата: ' + name)
                    else:
                        warnings.append('Неизвестна дата наблюдения: ' + name)
                    if f['quality'] != 'verified':
                        warnings.append('Качество ' + name + ': ' + f['quality'])
                    return Decimal(f['value'])

                price = field('price', 'percent_of_face' if bond else 'currency_per_security',
                              None if bond else listing.trading_currency)
                market_lot = field('lot_size', 'securities_per_lot')
                if market_lot is None or market_lot != multiplier:
                    blockers.append('Исходный лот не совпадает с сохранённым рыночным лотом')
                if listing.lot_size is not None and listing.lot_size != multiplier:
                    blockers.append('Исходный лот не совпадает с лотом каталога')
                if bond:
                    face = field('face_value', 'currency_per_security', instrument.face_currency)
                    accrued = field('accrued_interest', 'currency_per_security', listing.settlement_currency)
                    face_code, accrued_code = instrument.face_currency, listing.settlement_currency
                    if not face_code or not accrued_code:
                        blockers.append('Неизвестна валюта номинала/расчётов')
                    face_fx = fx(face_code, warnings) if face_code else None
                    accrued_fx = fx(accrued_code, warnings) if accrued_code else None
                    evidence.extend(fx_evidence[c] for c in (face_code, accrued_code) if c in fx_evidence)
                    if face_fx is None or accrued_fx is None:
                        blockers.append('Нет FX для номинала/НКД')
                    q = dict(price=price, lot=multiplier, face=face, accrued=accrued,
                             face_currency=face_code, accrued_currency=accrued_code)
                else:
                    code = listing.trading_currency
                    if not code:
                        blockers.append('Неизвестна валюта цены')
                    rate = fx(code, warnings) if code else None
                    if code in fx_evidence:
                        evidence.append(fx_evidence[code])
                    if rate is None:
                        blockers.append('Нет FX для валюты цены')
                    q = dict(price=price, lot=multiplier, currency=code)
                dates = {str(f.get('observed_at') or f.get('market_date')) for f in facts
                         if f['field'] in {'price', 'face_value', 'accrued_interest', 'lot_size'} and f['value'] is not None}
                if len(dates) > 1:
                    warnings.append('Смешанные даты полей оценки')
                if not blockers:
                    cost, value = _position_value(asset, q, rates)
                    if cost is None:
                        blockers.append('Недостаточно данных для стоимости лота')
            positions.append(PositionView(asset['ticker'], asset['group'], asset['target'],
                listing.id if listing else None, int(asset['lots']), quantity, cost, value,
                tuple(q.items()), selected, actual, version, run, checked, fallback,
                tuple(evidence), tuple(dict.fromkeys(warnings)), tuple(dict.fromkeys(blockers))))
        warnings = tuple(dict.fromkeys(w for p in positions for w in p.warnings))
        dates = {str(dict(e).get('observed_at') or dict(e).get('market_date') or dict(e).get('rate_date'))
                 for p in positions for e in p.evidence}
        if len(dates) > 1:
            warnings = (*warnings, 'Смешанные даты оценки позиций/FX')
        blockers = [f'{p.ticker}: {b}' for p in positions for b in p.blockers]
        blockers.extend(core.target_errors(data))
        if not positions:
            blockers.append('Нет позиций')
        known = _sum_values([p.value for p in positions if p.value is not None])
        return PortfolioView(now, tuple((g['name'], g['target']) for g in data['groups']), tuple(positions),
                             tuple((c, r) for c, r in rates.items() if r is not None), known,
                             bool(positions) and all(p.value is not None for p in positions), warnings, tuple(blockers))


@exact_context
def plan_purchases(snapshot, budget, *, acknowledge_warnings=False):
    """Pure plan on this immutable snapshot; no DB re-read, writes or refresh."""
    if snapshot.blockers:
        raise CatalogError('Расчёт недоступен: ' + '; '.join(snapshot.blockers))
    if snapshot.warnings and not acknowledge_warnings:
        raise CatalogError('Подтвердите использование данных с предупреждениями')
    data = dict(groups=[dict(name=n, target=t) for n, t in snapshot.groups],
                assets=[dict(ticker=p.ticker, group=p.group, target=p.target, lots=p.lots) for p in snapshot.positions],
                quotes={p.ticker: dict(p.quote) for p in snapshot.positions},
                fx={'rates': dict(snapshot.fx_rates)})
    counts, remaining = core.rebalance(data, budget, allow_stale_fx=True)
    before = tuple(p.value for p in snapshot.positions)
    after = tuple(p.value + n * p.lot_cost for p, n in zip(snapshot.positions, counts))
    total = snapshot.known_value
    warnings = (*snapshot.warnings,
                'Переходные позиции; денежные остатки и себестоимость не подтверждены.',
                'Бюджет — параметр сценария; комиссии, резерв, налоги и ограничения счетов не учтены.')
    targets = dict(snapshot.groups)
    return PurchasePlan(core.METHOD_VERSION, snapshot.valued_at, budget, tuple(counts), remaining, before, after,
                        tuple(weight(v, total) for v in before),
                        tuple(weight(v, total + budget) for v in after),
                        tuple(target_weight(targets[p.group], p.target) for p in snapshot.positions), warnings)
