"""Exact local market storage. This module never opens a provider connection.

Latest observations are stored per field so fallback retains each field's own
date, currency and quality. Daily and FX corrections retain prior revisions.
"""
from dataclasses import dataclass, replace
from datetime import date, datetime, UTC
from decimal import Decimal, InvalidOperation
import json
from uuid import uuid4

from capital_observatory.catalog import CatalogError, currency as catalog_currency, text_field as catalog_text
from capital_observatory.migrations import QUOTE_FIELDS


class MarketDataError(CatalogError):
    """Invalid local data or a correction requiring an explicit reason."""


def text_field(*args, **kwargs):
    try:
        return catalog_text(*args, **kwargs)
    except CatalogError as exc:
        raise MarketDataError(str(exc)) from exc


def currency(value):
    try:
        return catalog_currency(value)
    except CatalogError as exc:
        raise MarketDataError(str(exc)) from exc


def timestamp(value, *, optional=True):
    if value is None and optional:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise MarketDataError("Нужна дата со смещением UTC; наивное время не угадывается")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def day(value):
    if not isinstance(value, date) or isinstance(value, datetime):
        raise MarketDataError("Нужна календарная дата без времени")
    return value.isoformat()


def exact_number(value, *, minimum=None, strictly_positive=False):
    if value is None:
        return None
    if isinstance(value, (float, bool)) or not isinstance(value, (Decimal, str, int)):
        raise MarketDataError("Нужно точное десятичное значение; float запрещён")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise MarketDataError("Некорректное десятичное значение") from exc
    if (not number.is_finite() or (number and abs(number.adjusted()) > 100)
            or (strictly_positive and number <= 0) or (minimum is not None and number < minimum)):
        raise MarketDataError("Значение вне допустимого диапазона")
    if number == 0:
        return "0"
    result = format(number, "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


@dataclass(frozen=True)
class DataSource:
    id: str
    code: str
    name: str
    kind: str
    access_status: str


@dataclass(frozen=True, kw_only=True)
class QuoteValue:
    listing_id: str
    field: str
    value: Decimal | None
    unit: str = "unknown"
    currency: str | None = None
    observed_at: datetime | None = None
    market_date: date | None = None
    retrieved_at: datetime | None = None
    quality: str = "incomplete"
    missing_reason: str | None = None
    raw_market_time: str | None = None


@dataclass(frozen=True)
class DailyValue:
    quote: QuoteValue
    session_date: date
    finality: str


@dataclass(frozen=True)
class FxValue:
    base_currency: str
    quote_currency: str
    rate_date: date
    rate: Decimal
    retrieved_at: datetime | None = None
    quality: str = "legacy_unverified"


@dataclass(frozen=True)
class StoredQuote:
    source_id: str
    quote: QuoteValue
    recorded_at: datetime
    session_date: date | None = None
    finality: str | None = None
    revision: int | None = None
    correction_reason: str | None = None


@dataclass(frozen=True)
class StoredFx:
    source_id: str
    fx: FxValue
    recorded_at: datetime
    revision: int
    correction_reason: str | None


QUOTE_KEYS = ("listing_id", "field", "value", "unit", "currency", "observed_at", "market_date",
              "retrieved_at", "quality", "missing_reason", "raw_market_time")


class MarketStore:
    def __init__(self, catalog, *, clock=None):
        if catalog.schema_version != 2:
            raise MarketDataError("Рыночное хранилище требует миграцию v1→v2")
        self.catalog, self.db = catalog, catalog.db
        self.clock = clock or (lambda: datetime.now(UTC))

    def sources(self):
        return tuple(DataSource(**dict(row)) for row in self.db.execute("SELECT * FROM data_source ORDER BY code"))

    def add_source(self, code, name, *, kind="manual", access_status="local_only"):
        text_field(code, "source code", pattern=r"[A-Za-z0-9_.:-]{1,100}")
        text_field(name, "source name")
        if kind not in {"legacy", "manual", "provider"} or access_status not in {"local_only", "unverified", "disabled"}:
            raise MarketDataError("Некорректный тип или статус источника")
        if kind == "provider" and access_status == "local_only":
            raise MarketDataError("Условия провайдера должны быть проверены отдельно; local_only неприменим")
        item = DataSource(str(uuid4()), code, name, kind, access_status)
        with self.catalog.transaction():
            self.db.execute("INSERT INTO data_source VALUES (?, ?, ?, ?, ?)",
                            (item.id, item.code, item.name, item.kind, item.access_status))
        return item

    def _quote_values(self, quote):
        if quote.field not in QUOTE_FIELDS:
            raise MarketDataError("Неизвестное поле котировки")
        units = {
            "price": {"currency_per_security", "percent_of_face", "unknown"},
            "face_value": {"currency_per_security", "unknown"},
            "accrued_interest": {"currency_per_security", "unknown"},
            "yield_pct": {"percent_per_year"}, "turnover": {"currency_amount", "unknown"},
            "lot_size": {"securities_per_lot"},
        }
        if quote.unit not in units[quote.field]:
            raise MarketDataError("Единица не соответствует полю котировки")
        amount = exact_number(quote.value, minimum=None if quote.field == "yield_pct" else 0,
                              strictly_positive=quote.field in {"price", "face_value", "lot_size"})
        code = currency(quote.currency)
        if quote.unit in {"currency_per_security", "currency_amount"} and code is None:
            raise MarketDataError("Для денежной единицы обязательна валюта")
        if quote.quality not in {"verified", "legacy_unverified", "incomplete"}:
            raise MarketDataError("Неизвестное качество наблюдения")
        if amount is None:
            text_field(quote.missing_reason, "missing_reason")
        elif quote.missing_reason is not None:
            raise MarketDataError("Причина отсутствия задана для имеющегося значения")
        observed = timestamp(quote.observed_at)
        retrieved = timestamp(quote.retrieved_at)
        market_date = day(quote.market_date) if quote.market_date is not None else None
        if observed and retrieved and observed > retrieved:
            raise MarketDataError("Наблюдение позже времени получения")
        if quote.quality == "verified" and (not retrieved or not (observed or market_date) or quote.unit == "unknown"):
            raise MarketDataError("Проверенное наблюдение требует даты, времени получения и единицы")
        text_field(quote.raw_market_time, "raw_market_time", optional=True)
        return (quote.listing_id, quote.field, amount, quote.unit, code, observed, market_date,
                retrieved, quote.quality, quote.missing_reason, quote.raw_market_time)

    def _fx_values(self, value):
        base, quote = currency(value.base_currency), currency(value.quote_currency)
        if base is None or quote is None or base == quote:
            raise MarketDataError("Нужна пара разных валют; курс задан за одну единицу base")
        rate = exact_number(value.rate, strictly_positive=True)
        if rate is None or value.quality not in {"verified", "legacy_unverified"}:
            raise MarketDataError("Нужен курс и допустимое качество FX")
        retrieved = timestamp(value.retrieved_at)
        if value.quality == "verified" and retrieved is None:
            raise MarketDataError("Проверенный FX требует времени получения")
        return (base, quote, day(value.rate_date), rate, retrieved, value.quality)

    def save(self, source_id, *, latest=(), daily=(), fx=(), correction_reason=None):
        """One local business transaction. Provider errors/leases belong to MD-05/06."""
        with self.catalog.transaction():
            return self._save(source_id, latest=latest, daily=daily, fx=fx, correction_reason=correction_reason)

    def _save(self, source_id, *, latest=(), daily=(), fx=(), correction_reason=None):
        source = self.db.execute("SELECT * FROM data_source WHERE id=?", (source_id,)).fetchone()
        if source is None or source["access_status"] == "disabled":
            raise MarketDataError("Источник отсутствует или отключён")
        if correction_reason is not None:
            text_field(correction_reason, "correction_reason")
        recorded = timestamp(self.clock(), optional=False)
        count = 0
        seen = set()
        for item in latest:
            values = self._quote_values(item)
            key = (source_id, values[0], values[1])
            if key in seen:
                raise MarketDataError("Повтор ключа latest в одной партии")
            seen.add(key)
            old = self.db.execute("SELECT * FROM market_quote_latest WHERE source_id=? AND listing_id=? AND field=?", key).fetchone()
            if old:
                if item.value is None and old["value"] is not None:
                    continue
                if old["quality"] == "verified" and item.quality != "verified":
                    continue
                # Compare like timestamps only; receipt time is never a price date.
                comparable = next((field for field in ("observed_at", "market_date", "retrieved_at")
                                   if old[field] is not None and values[QUOTE_KEYS.index(field)] is not None), None)
                comparison = None if comparable is None else (values[QUOTE_KEYS.index(comparable)] > old[comparable]) - (values[QUOTE_KEYS.index(comparable)] < old[comparable])
                if comparison is not None and comparison < 0:
                    continue
                same = all(old[field] == values[i] for i, field in enumerate(QUOTE_KEYS)
                           if field not in {"retrieved_at", "raw_market_time"})
                if same:
                    continue
                if not correction_reason and (comparison != 1 or
                        (old["value"] is not None and (old["unit"], old["currency"]) != (item.unit, currency(item.currency)))):
                    raise MarketDataError("Изменение факта без более новой даты/с той же датой или смена единиц требует причины исправления")
                if correction_reason:
                    self.db.execute("INSERT INTO market_quote_correction VALUES (?,?,?,?,?,?,?,?)",
                                    (str(uuid4()), source_id, values[0], values[1],
                                     json.dumps(dict(old), ensure_ascii=False),
                                     json.dumps(dict(zip(QUOTE_KEYS, values)), ensure_ascii=False),
                                     correction_reason, recorded))
            self.db.execute("INSERT INTO market_quote_latest VALUES (" + ",".join("?" for _ in range(13)) + ") "
                            "ON CONFLICT(source_id,listing_id,field) DO UPDATE SET " +
                            ",".join(f"{key}=excluded.{key}" for key in (*QUOTE_KEYS[2:], "recorded_at")),
                            (source_id, *values, recorded))
            count += 1
        seen.clear()
        for item in daily:
            session = day(item.session_date)
            if item.finality not in {"preliminary", "confirmed"}:
                raise MarketDataError("Неизвестный статус дневного наблюдения")
            if item.quote.market_date is not None and day(item.quote.market_date) != session:
                raise MarketDataError("Дата дневного наблюдения не совпадает с сессией")
            values = self._quote_values(replace(item.quote, market_date=item.session_date))
            key = (source_id, values[0], session, values[1])
            if key in seen:
                raise MarketDataError("Повтор ключа daily в одной партии")
            seen.add(key)
            old = self.db.execute("SELECT * FROM market_quote_daily WHERE source_id=? AND listing_id=? AND session_date=? AND field=? ORDER BY revision DESC LIMIT 1", key).fetchone()
            revision = 1
            if old:
                revision = old["revision"] + 1
                if ((old["finality"] == "confirmed" and item.finality == "preliminary") or
                        (old["value"] is not None and item.quote.value is None) or
                        (old["quality"] == "verified" and item.quote.quality != "verified")):
                    continue
                same = all(old[field] == values[i] for i, field in enumerate(QUOTE_KEYS)
                           if field not in {"retrieved_at", "raw_market_time"})
                if same and old["finality"] == item.finality:
                    continue
                if old["finality"] == "confirmed" and not correction_reason:
                    raise MarketDataError("Изменение подтверждённого daily требует причины исправления")
                if old["retrieved_at"] and values[7] and values[7] < old["retrieved_at"]:
                    continue
            self.db.execute("INSERT INTO market_quote_daily VALUES (" + ",".join("?" for _ in range(17)) + ")",
                            (source_id, *values, recorded, session, item.finality, revision, correction_reason))
            count += 1
        seen.clear()
        for item in fx:
            values = self._fx_values(item)
            key = (source_id, *values[:3])
            if key in seen:
                raise MarketDataError("Повтор ключа FX в одной партии")
            seen.add(key)
            old = self.db.execute("SELECT * FROM fx_rate WHERE source_id=? AND base_currency=? AND quote_currency=? AND rate_date=? ORDER BY revision DESC LIMIT 1", key).fetchone()
            revision = 1
            if old:
                revision = old["revision"] + 1
                if old["rate"] == values[3] and old["quality"] == item.quality:
                    continue
                if old["quality"] == "verified" and item.quality != "verified":
                    continue
                if not correction_reason:
                    raise MarketDataError("Исправление FX за ту же дату требует причины")
            self.db.execute("INSERT INTO fx_rate VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (source_id, *values[:5], recorded, values[5], revision, correction_reason))
            count += 1
        return count

    def _read_quote(self, row):
        data = {key: row[key] for key in QUOTE_KEYS}
        data["value"] = Decimal(data["value"]) if data["value"] is not None else None
        for field in ("observed_at", "retrieved_at"):
            data[field] = datetime.fromisoformat(data[field]) if data[field] else None
        data["market_date"] = date.fromisoformat(data["market_date"]) if data["market_date"] else None
        daily = "session_date" in row.keys()
        return StoredQuote(row["source_id"], QuoteValue(**data), datetime.fromisoformat(row["recorded_at"]),
                           date.fromisoformat(row["session_date"]) if daily else None,
                           row["finality"] if daily else None, row["revision"] if daily else None,
                           row["correction_reason"] if daily else None)

    def latest(self):
        return tuple(self._read_quote(row) for row in self.db.execute(
            "SELECT * FROM market_quote_latest ORDER BY source_id,listing_id,field"))

    def daily(self, *, history=False):
        sql = "SELECT d.* FROM market_quote_daily d"
        if not history:
            sql += " WHERE revision=(SELECT MAX(revision) FROM market_quote_daily v WHERE v.source_id=d.source_id AND v.listing_id=d.listing_id AND v.session_date=d.session_date AND v.field=d.field)"
        return tuple(self._read_quote(row) for row in self.db.execute(sql + " ORDER BY source_id,listing_id,session_date,field,revision"))

    def fx_rates(self, *, as_of=None, history=False):
        sql, args = "SELECT f.* FROM fx_rate f", ()
        conditions = []
        if as_of is not None:
            conditions.append("rate_date<=?")
            args = (day(as_of),)
        if not history:
            conditions.append("revision=(SELECT MAX(revision) FROM fx_rate v WHERE v.source_id=f.source_id AND v.base_currency=f.base_currency AND v.quote_currency=f.quote_currency AND v.rate_date=f.rate_date)")
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        result = []
        for row in self.db.execute(sql + " ORDER BY source_id,base_currency,quote_currency,rate_date,revision", args):
            fx = FxValue(row["base_currency"], row["quote_currency"], date.fromisoformat(row["rate_date"]),
                         Decimal(row["rate"]), datetime.fromisoformat(row["retrieved_at"]) if row["retrieved_at"] else None, row["quality"])
            result.append(StoredFx(row["source_id"], fx, datetime.fromisoformat(row["recorded_at"]), row["revision"], row["correction_reason"]))
        return tuple(result)

    def imports(self):
        return tuple(dict(row) for row in self.db.execute("SELECT * FROM market_import ORDER BY imported_at,id"))

    def version(self):
        import hashlib
        snapshot = [self.catalog._version()]
        for table in ("data_source", "market_quote_latest", "market_quote_daily", "fx_rate", "market_import", "market_quote_correction"):
            columns = len(self.db.execute(f"PRAGMA table_info({table})").fetchall())
            ordering = ",".join(str(i + 1) for i in range(columns))
            snapshot.append([tuple(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY {ordering}")])
        return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False).encode()).hexdigest()
