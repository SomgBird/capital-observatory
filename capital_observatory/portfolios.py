"""PF-01 metadata directory. Positions, cash and valuation belong to the ledger."""
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, UTC
import sqlite3
from uuid import uuid4

from capital_observatory.catalog import CatalogError, currency
from capital_observatory.market_data import timestamp


class PortfolioError(CatalogError):
    pass


@dataclass(frozen=True)
class Portfolio:
    id: str
    name: str
    description: str
    base_currency: str
    kind: str
    status: str
    horizon_date: str | None
    goal: str
    benchmark: str
    notes: str
    risk_level: str
    created_at: str
    updated_at: str
    revision: int


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    account_type: str
    institution: str
    description: str
    notes: str
    restrictions: str
    status: str
    created_at: str
    updated_at: str
    revision: int


@dataclass(frozen=True)
class PortfolioAccount:
    portfolio_id: str
    account_id: str
    created_at: str


@dataclass(frozen=True)
class PortfolioContext:
    portfolio_id: str | None
    portfolios: tuple[Portfolio, ...]
    accounts: tuple[Account, ...]
    links: tuple[PortfolioAccount, ...]


@dataclass(frozen=True)
class DirectorySnapshot:
    portfolios: tuple[Portfolio, ...]
    accounts: tuple[Account, ...]
    links: tuple[PortfolioAccount, ...]


def select_context(snapshot, portfolio_id=None):
    portfolios, accounts, links = snapshot.portfolios, snapshot.accounts, snapshot.links
    if portfolio_id is None:
        portfolios = tuple(p for p in portfolios if p.kind == 'real')
        accounts = tuple(a for a in accounts if a.account_type != 'virtual')
    else:
        portfolios = tuple(p for p in portfolios if p.id == portfolio_id)
        if not portfolios:
            raise PortfolioError('Портфель не найден; обновите список')
        ids = {l.account_id for l in links if l.portfolio_id == portfolio_id}
        accounts = tuple(a for a in accounts if a.id in ids)
    pids, aids = {p.id for p in portfolios}, {a.id for a in accounts}
    return PortfolioContext(portfolio_id, portfolios, accounts,
                            tuple(l for l in links if l.portfolio_id in pids and l.account_id in aids))


def text(value, name, *, required=False, maximum=4000):
    if (not isinstance(value, str) or len(value) > maximum
            or (required and (not value.strip() or value != value.strip()))
            or any(ord(c) < 32 and c not in '\n\t' for c in value)
            or (maximum <= 200 and any(c in value for c in '\n\t'))):
        raise PortfolioError('Некорректное поле: ' + name)
    return value


class PortfolioDirectory:
    def __init__(self, catalog, *, clock=None):
        if catalog.schema_version < 8:
            raise PortfolioError('Портфели и счета требуют явной миграции копии БД до v8 с backup')
        self.catalog, self.db = catalog, catalog.db
        self.clock = clock or (lambda: datetime.now(UTC))

    def _now(self):
        return timestamp(self.clock(), optional=False)

    def _get(self, table, identity):
        row = self.db.execute(f'SELECT * FROM {table} WHERE id=?', (identity,)).fetchone()
        if row is None:
            raise PortfolioError('Портфель или счёт не найден; обновите список')
        return (Portfolio if table == 'portfolio' else Account)(**dict(row))

    def portfolio(self, identity):
        return self._get('portfolio', identity)

    def account(self, identity):
        return self._get('account', identity)

    def portfolios(self):
        return tuple(Portfolio(**dict(row)) for row in self.db.execute('SELECT * FROM portfolio ORDER BY name,id'))

    def accounts(self):
        return tuple(Account(**dict(row)) for row in self.db.execute('SELECT * FROM account ORDER BY name,id'))

    def links(self):
        return tuple(PortfolioAccount(**dict(row)) for row in self.db.execute(
            'SELECT * FROM portfolio_account ORDER BY portfolio_id,account_id'))

    def read(self):
        with self.catalog.transaction(write=False):
            return DirectorySnapshot(self.portfolios(), self.accounts(), self.links())

    def _validate(self, item):
        text(item.name, 'название', required=True, maximum=200)
        if item.status not in {'active', 'archived'}:
            raise PortfolioError('Статус должен быть active или archived')
        for name in ('description', 'notes'):
            text(getattr(item, name), name)
        if isinstance(item, Portfolio):
            if item.kind not in {'real', 'virtual'}:
                raise PortfolioError('Тип портфеля должен быть real или virtual')
            if currency(item.base_currency) is None or item.base_currency != currency(item.base_currency):
                raise PortfolioError('Нужна каноническая трёхбуквенная валюта учёта')
            if item.horizon_date is not None:
                try:
                    if date.fromisoformat(item.horizon_date).isoformat() != item.horizon_date:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise PortfolioError('Горизонт должен быть датой YYYY-MM-DD или null') from None
            for name in ('goal', 'benchmark', 'risk_level'):
                text(getattr(item, name), name, maximum=200 if name != 'goal' else 4000)
        else:
            if item.account_type not in {'broker', 'iis', 'bank', 'cash', 'virtual'}:
                raise PortfolioError('Неизвестный тип счёта')
            text(item.institution, 'организация', maximum=200)
            text(item.restrictions, 'описание ограничений')
        return item

    def _insert(self, table, item):
        self._validate(item)
        data = asdict(item)
        with self.catalog.transaction():
            self.db.execute(f'INSERT INTO {table} ({",".join(data)}) VALUES ({",".join("?" for _ in data)})', tuple(data.values()))
        return item

    def create_portfolio(self, name, *, base_currency='RUB', kind='real', description='',
                         status='active', horizon_date=None, goal='', benchmark='', notes='', risk_level=''):
        now = self._now()
        item = Portfolio(str(uuid4()), name, description, base_currency, kind, status,
                         horizon_date, goal, benchmark, notes, risk_level, now, now, 1)
        return self._insert('portfolio', item)

    def create_account(self, name, *, account_type='broker', institution='', description='',
                       notes='', restrictions='', status='active'):
        now = self._now()
        return self._insert('account', Account(str(uuid4()), name, account_type, institution,
                            description, notes, restrictions, status, now, now, 1))

    def _check_revision(self, item, expected_revision):
        if type(expected_revision) is not int or expected_revision != item.revision:
            raise PortfolioError('Запись изменена другим окном; обновите данные перед сохранением')

    def _update(self, table, identity, expected_revision, changes):
        allowed = ({'name', 'description', 'status', 'horizon_date', 'goal', 'benchmark', 'notes', 'risk_level'}
                   if table == 'portfolio' else {'name', 'account_type', 'institution', 'description', 'notes', 'restrictions', 'status'})
        if not changes or not set(changes) <= allowed:
            raise PortfolioError('Недопустимые поля изменения; идентичность/тип real/virtual и валюта портфеля неизменны')
        with self.catalog.transaction():
            old = self._get(table, identity)
            self._check_revision(old, expected_revision)
            item = self._validate(replace(old, **changes))
            if isinstance(item, Account) and (item.account_type == 'virtual') != (old.account_type == 'virtual'):
                raise PortfolioError('Нельзя преобразовать реальный счёт в виртуальный или обратно')
            if item == old:
                return old
            now = max(self._now(), old.updated_at)
            item = replace(item, updated_at=now, revision=old.revision + 1)
            values = {**changes, 'updated_at': now, 'revision': item.revision}
            self.db.execute(f'UPDATE {table} SET {",".join(k + "=?" for k in values)} WHERE id=?',
                            (*values.values(), identity))
            return item

    def update_portfolio(self, identity, expected_revision, **changes):
        return self._update('portfolio', identity, expected_revision, changes)

    def update_account(self, identity, expected_revision, **changes):
        return self._update('account', identity, expected_revision, changes)

    def _delete(self, table, identity, expected_revision):
        with self.catalog.transaction():
            self._check_revision(self._get(table, identity), expected_revision)
            key = 'portfolio_id' if table == 'portfolio' else 'account_id'
            if self.db.execute(f'SELECT 1 FROM portfolio_account WHERE {key}=?', (identity,)).fetchone():
                raise PortfolioError('Сначала удалите связи; связанный портфель/счёт можно архивировать')
            try:
                self.db.execute(f'DELETE FROM {table} WHERE id=?', (identity,))
            except sqlite3.IntegrityError as exc:
                raise PortfolioError('Запись используется; физическое удаление запрещено') from exc

    def delete_portfolio(self, identity, expected_revision):
        self._delete('portfolio', identity, expected_revision)

    def delete_account(self, identity, expected_revision):
        self._delete('account', identity, expected_revision)

    def link(self, portfolio_id, account_id):
        with self.catalog.transaction():
            portfolio, account = self.portfolio(portfolio_id), self.account(account_id)
            if self.db.execute('SELECT 1 FROM portfolio_account WHERE portfolio_id=? AND account_id=?',
                               (portfolio_id, account_id)).fetchone():
                return False
            if portfolio.kind != ('virtual' if account.account_type == 'virtual' else 'real'):
                raise PortfolioError('Реальные и виртуальные портфели/счета нельзя связывать')
            if portfolio.status != 'active' or account.status != 'active':
                raise PortfolioError('Новая связь требует активных портфеля и счёта')
            self.db.execute('INSERT INTO portfolio_account VALUES (?,?,?)', (portfolio_id, account_id, self._now()))
            return True

    def unlink(self, portfolio_id, account_id):
        with self.catalog.transaction():
            self.portfolio(portfolio_id)
            self.account(account_id)
            try:
                return bool(self.db.execute('DELETE FROM portfolio_account WHERE portfolio_id=? AND account_id=?',
                                           (portfolio_id, account_id)).rowcount)
            except sqlite3.IntegrityError as exc:
                raise PortfolioError('Связь используется операциями; удаление запрещено') from exc

    def context(self, portfolio_id=None):
        """Metadata only. All-real includes unlinked and archived real accounts.

        Archiving is presentation lifecycle, never removal of existing capital.
        No synthetic zero balances or valuation are returned before the ledger.
        """
        return select_context(self.read(), portfolio_id)
