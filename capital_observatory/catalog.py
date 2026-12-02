"""Shared instrument catalogue, exact SQLite storage and legacy import use cases.

No prices, holdings, financial calculations or provider calls belong here.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, UTC
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from uuid import UUID, uuid4

from capital_observatory.migrations import SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8, SCHEMA_VERSION, V1_COLUMNS, V2_COLUMNS, V3_COLUMNS, V4_COLUMNS, V5_COLUMNS, V6_COLUMNS, V7_COLUMNS, V8_COLUMNS, V8_TRIGGERS


class CatalogError(ValueError):
    """Invalid catalogue input, conflicting identity or stale import preview."""


KINDS = {"unknown", "equity", "bond", "fund", "deposit", "currency", "commodity"}
SCHEMA = (
    """CREATE TABLE instrument (
        id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL CHECK(length(trim(name)) > 0),
        kind TEXT NOT NULL CHECK(kind IN
            ('unknown','equity','bond','fund','deposit','currency','commodity')),
        isin TEXT UNIQUE, face_currency TEXT,
        status TEXT NOT NULL CHECK(status IN ('unknown','active','inactive'))
    )""",
    """CREATE TABLE trading_listing (
        id TEXT PRIMARY KEY NOT NULL,
        instrument_id TEXT NOT NULL REFERENCES instrument(id) ON DELETE RESTRICT,
        venue TEXT NOT NULL, board TEXT NOT NULL, symbol TEXT NOT NULL,
        trading_currency TEXT, settlement_currency TEXT,
        lot_size TEXT CHECK(lot_size IS NULL OR typeof(lot_size) = 'text'),
        UNIQUE(venue, board, symbol)
    )""",
    "CREATE INDEX listing_instrument ON trading_listing(instrument_id)",
    """CREATE TABLE external_identifier (
        namespace TEXT NOT NULL, value TEXT NOT NULL,
        instrument_id TEXT NOT NULL REFERENCES instrument(id) ON DELETE RESTRICT,
        source_sha256 TEXT, PRIMARY KEY(namespace, value)
    )""",
)


def text_field(value, field, *, optional=False, pattern=None):
    if value is None and optional:
        return None
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > 300 or any(ord(c) < 32 for c in value)):
        raise CatalogError(f"Некорректное поле {field}")
    if pattern and not re.fullmatch(pattern, value):
        raise CatalogError(f"Некорректное поле {field}")
    return value


def currency(value):
    if value == "SUR":
        value = "RUB"
    return text_field(value, "currency", optional=True, pattern=r"[A-Z]{3}")


def decimal_text(value):
    """Positive quantities: exact plain decimal text, no float or rounding."""
    if value is None:
        return None
    if isinstance(value, (float, bool)) or not isinstance(value, (str, int, Decimal)):
        raise CatalogError("Размер лота должен быть точным десятичным числом")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise CatalogError("Некорректный размер лота") from exc
    if not number.is_finite() or number <= 0 or abs(number.adjusted()) > 100:
        raise CatalogError("Размер лота должен быть конечным положительным числом")
    result = format(number, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def valid_isin(value):
    if value is None:
        return None
    text_field(value, "ISIN", pattern=r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
    digits = "".join(str(ord(c) - 55) if c.isalpha() else c for c in value)
    total = 0
    for i, char in enumerate(reversed(digits)):
        digit = int(char) * (2 if i % 2 else 1)
        total += digit // 10 + digit % 10
    if total % 10:
        raise CatalogError("Неверная контрольная цифра ISIN")
    return value


@dataclass(frozen=True)
class Instrument:
    id: str
    name: str
    kind: str = "unknown"
    isin: str | None = None
    face_currency: str | None = None
    status: str = "unknown"


@dataclass(frozen=True)
class TradingListing:
    id: str
    instrument_id: str
    venue: str
    board: str
    symbol: str
    trading_currency: str | None = None
    settlement_currency: str | None = None
    lot_size: Decimal | None = None


@dataclass(frozen=True)
class ImportRow:
    ticker: str
    instrument: Instrument
    listing: TradingListing | None
    new_instrument: bool
    new_identifier: bool
    new_listing: bool
    warnings: tuple[str, ...]
    conflicts: tuple[str, ...]


@dataclass(frozen=True)
class ImportPreview:
    source: Path
    source_sha256: str
    namespace: str
    catalog_version: str
    rows: tuple[ImportRow, ...]

    @property
    def conflicts(self):
        return tuple(message for row in self.rows for message in row.conflicts)


class Catalog:
    def __init__(self, path, *, create=False):
        self.path = Path(path).resolve()
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = "rwc" if create else "rw"
        self.db = sqlite3.connect(self.path.as_uri() + f"?mode={mode}", uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA busy_timeout = 5000")
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and create:
                with self.transaction():
                    # Recheck after taking the write lock (concurrent first start).
                    if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                        if self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone():
                            raise CatalogError("Неизвестная непустая БД; автоматическая миграция запрещена")
                        for statement in SCHEMA:
                            self.db.execute(statement)
                        self._apply_market_schema()
                        self._apply_source_schema()
                        self._apply_sync_schema()
                        self._apply_result_schema()
                        self._apply_refresh_schema()
                        self._apply_history_schema()
                        self._apply_directory_schema()
            elif version not in (1, 2, 3, 4, 5, 6, 7, SCHEMA_VERSION):
                raise CatalogError(f"Неподдерживаемая версия схемы: {version}")
            self._check_schema()
        except Exception:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.db.close()

    @property
    def schema_version(self):
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    def _check_schema(self):
        if self.schema_version not in (1, 2, 3, 4, 5, 6, 7, SCHEMA_VERSION):
            raise CatalogError("Неподдерживаемая версия схемы")
        columns = dict(V1_COLUMNS)
        if self.schema_version >= 2:
            columns.update(V2_COLUMNS)
        if self.schema_version >= 3:
            columns.update(V3_COLUMNS)
        if self.schema_version >= 4:
            columns.update(V4_COLUMNS)
        if self.schema_version >= 5:
            columns.update(V5_COLUMNS)
        if self.schema_version >= 6:
            columns.update(V6_COLUMNS)
        if self.schema_version >= 7:
            columns.update(V7_COLUMNS)
        if self.schema_version >= 8:
            columns.update(V8_COLUMNS)
            triggers = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
            if not set(V8_TRIGGERS) <= triggers:
                raise CatalogError('Отсутствуют ограничения связей портфелей и счетов; БД не изменена')
        for table, expected in columns.items():
            actual = [row[1] for row in self.db.execute(f"PRAGMA table_info({table})")]
            if actual != expected.split():
                raise CatalogError(f"Неподдерживаемая структура таблицы {table}; БД не изменена")

    def _apply_market_schema(self):
        for statement in SCHEMA_V2:
            self.db.execute(statement)
        self.db.execute("INSERT INTO schema_migration VALUES (2, ?, ?)",
                        ("local market storage", datetime.now(UTC).isoformat(timespec="microseconds")))
        self.db.execute("PRAGMA user_version = 2")

    def _apply_source_schema(self):
        for statement in SCHEMA_V3:
            self.db.execute(statement)
        self.db.execute("INSERT INTO schema_migration VALUES (3, ?, ?)",
                        ("versioned source routing", datetime.now(UTC).isoformat(timespec="microseconds")))
        self.db.execute("PRAGMA user_version = 3")

    def _apply_sync_schema(self):
        for statement in SCHEMA_V4:
            self.db.execute(statement)
        self.db.execute("INSERT INTO schema_migration VALUES (4, ?, ?)",
                        ("persistent refresh coordinator", datetime.now(UTC).isoformat(timespec="microseconds")))
        self.db.execute("PRAGMA user_version = 4")

    def _apply_result_schema(self):
        for statement in SCHEMA_V5:
            self.db.execute(statement)
        self.db.execute("INSERT INTO schema_migration VALUES (5, ?, ?)",
                        ("validated market results", datetime.now(UTC).isoformat(timespec="microseconds")))
        self.db.execute("PRAGMA user_version = 5")

    def _apply_refresh_schema(self):
        for statement in SCHEMA_V6:
            self.db.execute(statement)
        self.db.execute("INSERT INTO schema_migration VALUES (6, ?, ?)",
                        ("refresh scope and source access", datetime.now(UTC).isoformat(timespec="microseconds")))
        self.db.execute("PRAGMA user_version = 6")

    def _apply_history_schema(self):
        for statement in SCHEMA_V7:
            self.db.execute(statement)
        self.db.execute("INSERT INTO schema_migration VALUES (7, ?, ?)",
                        ("incremental daily history", datetime.now(UTC).isoformat(timespec="microseconds")))
        self.db.execute("PRAGMA user_version = 7")

    def _database_version(self):
        # Includes observations/configuration, not only catalogue rows.
        return (self.schema_version, hashlib.sha256("\n".join(self.db.iterdump()).encode("utf-8")).hexdigest())

    def _apply_directory_schema(self):
        for statement in SCHEMA_V8:
            self.db.execute(statement)
        self.db.execute('INSERT INTO schema_migration VALUES (8, ?, ?)',
                        ('portfolio and account directory', datetime.now(UTC).isoformat(timespec='microseconds')))
        self.db.execute('PRAGMA user_version = 8')

    def migrate(self, *, target_version=SCHEMA_VERSION):
        """Explicit additive upgrade with backup; never silently upgrade on open."""
        if target_version not in (2, 3, 4, 5, 6, 7, 8) or target_version < self.schema_version:
            raise CatalogError("Неподдерживаемая версия для миграции")
        if self.schema_version == target_version:
            return None
        self._check_schema()
        backup = self.backup()
        with Catalog(backup) as prior:
            backed_up_catalog = prior._database_version()
        with self.transaction():
            # Another process may have completed the migration while we backed up.
            if self.schema_version < target_version:
                self._check_schema()
                if self._database_version() != backed_up_catalog:
                    raise CatalogError("Каталог изменился после резервной копии; повторите миграцию")
                if self.schema_version == 1:
                    self._apply_market_schema()
                if self.schema_version == 2 and target_version >= 3:
                    self._apply_source_schema()
                if self.schema_version == 3 and target_version >= 4:
                    self._apply_sync_schema()
                if self.schema_version == 4 and target_version >= 5:
                    self._apply_result_schema()
                if self.schema_version == 5 and target_version >= 6:
                    self._apply_refresh_schema()
                if self.schema_version == 6 and target_version >= 7:
                    self._apply_history_schema()
                if self.schema_version == 7 and target_version >= 8:
                    self._apply_directory_schema()
            self._check_schema()
        return backup

    @contextmanager
    def transaction(self, *, write=True):
        self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def instruments(self):
        return tuple(Instrument(**dict(row)) for row in self.db.execute(
            "SELECT * FROM instrument ORDER BY name, id"))

    def listings(self, instrument_id=None):
        sql, args = "SELECT * FROM trading_listing", ()
        if instrument_id is not None:
            sql, args = sql + " WHERE instrument_id = ?", (instrument_id,)
        result = []
        for row in self.db.execute(sql + " ORDER BY venue, board, symbol", args):
            values = dict(row)
            values["lot_size"] = Decimal(values["lot_size"]) if values["lot_size"] else None
            result.append(TradingListing(**values))
        return tuple(result)

    def resolve(self, namespace, value):
        row = self.db.execute("SELECT instrument_id FROM external_identifier "
                              "WHERE namespace=? AND value=?", (namespace, value)).fetchone()
        return row[0] if row else None

    def _version(self):
        snapshot = [tuple(tuple(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY 1, 2"))
                    for table in ("instrument", "trading_listing", "external_identifier")]
        return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest()

    def _insert_instrument(self, item):
        UUID(item.id)
        text_field(item.name, "name")
        if item.kind not in KINDS or item.status not in {"unknown", "active", "inactive"}:
            raise CatalogError("Неизвестный тип или статус инструмента")
        self.db.execute("INSERT INTO instrument VALUES (?, ?, ?, ?, ?, ?)",
                        (item.id, item.name, item.kind, valid_isin(item.isin),
                         currency(item.face_currency), item.status))

    def _insert_listing(self, item):
        UUID(item.id)
        UUID(item.instrument_id)
        for key in ("venue", "board", "symbol"):
            text_field(getattr(item, key), key)
        self.db.execute("INSERT INTO trading_listing VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (item.id, item.instrument_id, item.venue, item.board, item.symbol,
                         currency(item.trading_currency), currency(item.settlement_currency),
                         decimal_text(item.lot_size)))

    def add_instrument(self, name, *, kind="unknown", isin=None, face_currency=None, status="unknown"):
        item = Instrument(str(uuid4()), name, kind, isin, currency(face_currency), status)
        with self.transaction():
            self._insert_instrument(item)
        return item

    def add_listing(self, instrument_id, venue, board, symbol, *, trading_currency=None,
                    settlement_currency=None, lot_size=None):
        exact = decimal_text(lot_size)
        item = TradingListing(str(uuid4()), instrument_id, venue, board, symbol,
                              currency(trading_currency), currency(settlement_currency),
                              Decimal(exact) if exact is not None else None)
        with self.transaction():
            self._insert_listing(item)
        return item

    def add_identifier(self, instrument_id, namespace, value):
        """Explicit aliases preserve UUIDs when a symbol changes or is ambiguous."""
        text_field(namespace, "namespace")
        text_field(value, "identifier")
        with self.transaction():
            self.db.execute("INSERT INTO external_identifier VALUES (?, ?, ?, NULL)",
                            (namespace, value, instrument_id))

    def preview_legacy(self, path, *, scope="portfolio-moex"):
        # All identity lookups and the optimistic version use one read snapshot.
        with self.transaction(write=False):
            return self._preview_legacy(path, scope=scope)

    def _preview_legacy(self, path, *, scope):
        text_field(scope, "legacy scope", pattern=r"[A-Za-z0-9_.-]{1,80}")
        source = Path(path).resolve()
        raw = source.read_bytes()
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise CatalogError("Повторяющийся ключ JSON")
                result[key] = value
            return result
        def invalid_constant(value):
            raise CatalogError("Неконечное число JSON")
        try:
            data = json.loads(raw.decode("utf-8-sig"), parse_float=Decimal,
                              parse_constant=invalid_constant, object_pairs_hook=unique_object)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise CatalogError("Не удалось прочитать legacy JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("assets"), list) or not isinstance(data.get("quotes"), dict):
            raise CatalogError("Нужны assets[] и quotes{} из legacy JSON")
        namespace = "legacy:" + scope
        instruments = {item.id: item for item in self.instruments()}
        by_isin = {item.isin: item for item in instruments.values() if item.isin}
        listings = {(item.venue, item.board, item.symbol): item for item in self.listings()}
        rows, seen = [], set()
        for asset in data["assets"]:
            if not isinstance(asset, dict):
                raise CatalogError("Некорректная строка assets")
            ticker = text_field(asset.get("ticker"), "ticker", pattern=r"[A-Z0-9_.-]{1,40}")
            if ticker in seen:
                raise CatalogError("Повтор тикера внутри legacy scope; требуется ручное соответствие")
            seen.add(ticker)
            quote = data["quotes"].get(ticker, {})
            if not isinstance(quote, dict):
                raise CatalogError("Некорректные метаданные инструмента")
            isin = valid_isin(quote.get("isin"))
            name = text_field(quote.get("name") or ticker, "name")
            face_currency = currency(quote.get("face_currency"))
            resolved = self.resolve(namespace, ticker)
            existing = instruments.get(resolved) if resolved else by_isin.get(isin)
            item = existing or Instrument(str(uuid4()), name, isin=isin, face_currency=face_currency)
            warnings, conflicts = [], []
            if existing:
                for field, incoming in (("isin", isin), ("face_currency", face_currency)):
                    if incoming is not None and incoming != getattr(existing, field):
                        conflicts.append(f"{ticker}: изменилось поле {field}; нужно явное исправление")
                if name != ticker and name != existing.name:
                    warnings.append("Новое имя не применено; сохранено существующее имя")
            else:
                warnings.append("Тип и статус неизвестны; категория портфеля не доказывает тип бумаги")
            board = text_field(quote.get("board") or None, "board", optional=True, pattern=r"[A-Z0-9_.-]{1,40}")
            listing, new_listing = None, False
            if board:
                # Provenance: this legacy application obtains all exchange quotes from MOEX.
                exact = decimal_text(quote.get("lot"))
                incoming = TradingListing(str(uuid4()), item.id, "MOEX", board, ticker,
                                          settlement_currency=currency(quote.get("settlement_currency")),
                                          lot_size=Decimal(exact) if exact is not None else None)
                listing = listings.get(("MOEX", board, ticker))
                if listing:
                    if listing.instrument_id != item.id:
                        conflicts.append(f"{ticker}: листинг уже принадлежит другому инструменту")
                    for field in ("lot_size", "settlement_currency"):
                        if getattr(incoming, field) is not None and getattr(incoming, field) != getattr(listing, field):
                            conflicts.append(f"{ticker}: изменилось поле листинга {field}")
                else:
                    listing, new_listing = incoming, True
                    listings[("MOEX", board, ticker)] = listing
                if exact is None:
                    warnings.append("Размер лота неизвестен")
            else:
                warnings.append("Торговый режим неизвестен; листинг не создан")
            if item.isin is None:
                warnings.append("ISIN отсутствует")
            if existing is None:
                instruments[item.id] = item
                if isin:
                    by_isin[isin] = item
            rows.append(ImportRow(ticker, item, listing, existing is None, resolved is None,
                                  new_listing, tuple(warnings), tuple(conflicts)))
        return ImportPreview(source, hashlib.sha256(raw).hexdigest(), namespace,
                             self._version(), tuple(rows))

    def backup(self):
        directory = self.path.parent / "backups"
        directory.mkdir(exist_ok=True)
        path = directory / (self.path.stem + "-" + str(uuid4()) + ".sqlite3")
        with closing(sqlite3.connect(path)) as target:
            self.db.backup(target)
        return path

    def apply_legacy(self, preview):
        """Apply exactly the reviewed snapshot; every row commits or none does."""
        if preview.conflicts:
            raise CatalogError("Конфликты соответствий: " + "; ".join(preview.conflicts))
        if hashlib.sha256(preview.source.read_bytes()).hexdigest() != preview.source_sha256:
            raise CatalogError("Исходный файл изменился; повторите предпросмотр")
        # Backup API copies a consistent SQLite snapshot, including journal contents.
        backup = self.backup()
        try:
            with self.transaction():
                if self._version() != preview.catalog_version:
                    raise CatalogError("Каталог изменился; повторите предпросмотр")
                for row in preview.rows:
                    if row.new_instrument:
                        self._insert_instrument(row.instrument)
                    if row.new_identifier:
                        self.db.execute("INSERT INTO external_identifier VALUES (?, ?, ?, ?)",
                                        (preview.namespace, row.ticker, row.instrument.id, preview.source_sha256))
                    if row.new_listing:
                        self._insert_listing(row.listing)
        except sqlite3.IntegrityError as exc:
            raise CatalogError("Конфликт целостности; вся партия отменена") from exc
        return backup
