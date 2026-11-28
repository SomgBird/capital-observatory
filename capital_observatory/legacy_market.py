"""Explicit import of an existing local cache, without contacting its provider.

The legacy market_time can mean SYSTIME, UPDATETIME or PREVDATE. Its semantics
have not been verified: preserve it verbatim, never relabel it as a quote date.
"""
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from capital_observatory.catalog import currency, text_field
from capital_observatory.market_data import FxValue, MarketDataError, MarketStore, QuoteValue, exact_number, timestamp


@dataclass(frozen=True)
class MarketPreview:
    source: Path
    source_sha256: str
    store_version: str
    source_code: str
    quotes: tuple[QuoteValue, ...]
    fx: tuple[FxValue, ...]
    warnings: tuple[str, ...]


def _load(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise MarketDataError("Повтор ключа JSON")
            result[key] = value
        return result
    def invalid(value):
        raise MarketDataError("Неконечное число JSON")
    try:
        return json.loads(raw.decode("utf-8-sig"), parse_float=Decimal,
                          object_pairs_hook=unique, parse_constant=invalid)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise MarketDataError("Некорректный legacy JSON") from exc


def _retrieved(value, warnings, label):
    if value is None or value == "":
        warnings.append(f"{label}: время получения отсутствует")
        return None
    try:
        parsed = datetime.fromisoformat(value)
        timestamp(parsed, optional=False)
        return parsed
    except (TypeError, ValueError):
        warnings.append(f"{label}: время получения без однозначного UTC-смещения; сохранено неизвестным")
        return None


def preview_legacy_market(catalog, path, *, scope="portfolio-moex"):
    store = MarketStore(catalog)
    text_field(scope, "scope", pattern=r"[A-Za-z0-9_.-]{1,80}")
    source = Path(path).resolve()
    raw = source.read_bytes()
    data = _load(raw)
    if not isinstance(data, dict) or not isinstance(data.get("assets"), list) or not isinstance(data.get("quotes"), dict):
        raise MarketDataError("Нужны assets[] и quotes{}")
    warnings, quotes, rates, seen = [], [], [], set()
    with catalog.transaction(write=False):
        listings = {(item.instrument_id, item.board, item.symbol): item for item in catalog.listings() if item.venue == "MOEX"}
        for asset in data["assets"]:
            if not isinstance(asset, dict):
                raise MarketDataError("Некорректная строка assets")
            ticker = text_field(asset.get("ticker"), "ticker", pattern=r"[A-Z0-9_.-]{1,40}")
            if ticker in seen:
                raise MarketDataError("Повтор тикера в исходнике")
            seen.add(ticker)
            instrument_id = catalog.resolve("legacy:" + scope, ticker)
            if instrument_id is None:
                raise MarketDataError("Сначала перенесите справочник с тем же scope")
            quote = data["quotes"].get(ticker)
            if quote is None:
                warnings.append(f"{ticker}: котировка отсутствует")
                continue
            if not isinstance(quote, dict):
                raise MarketDataError("Некорректная запись quotes")
            listing = listings.get((instrument_id, quote.get("board"), ticker))
            if listing is None:
                warnings.append(f"{ticker}: нет точного листинга; котировка не импортируется")
                continue
            retrieved = _retrieved(quote.get("updated"), warnings, ticker)
            raw_time = quote.get("market_time") or None
            text_field(raw_time, "market_time", optional=True)
            warnings.append(f"{ticker}: дата/единица цены не подтверждены; market_time сохранён как исходная строка")
            mappings = (
                ("price", "price", "unknown", None),
                ("accrued", "accrued_interest", "currency_per_security", quote.get("accrued_currency") or None),
                ("face", "face_value", "currency_per_security", quote.get("face_currency") or None),
                ("yield", "yield_pct", "percent_per_year", None),
                ("lot", "lot_size", "securities_per_lot", None),
            )
            for legacy, field, unit, code in mappings:
                if legacy not in quote and legacy != "price":
                    continue
                value = quote.get(legacy)
                quality = "legacy_unverified"
                missing_reason = "Нет значения в legacy-кэше" if value is None else None
                try:
                    exact_number(value, minimum=None if field == "yield_pct" else 0,
                                 strictly_positive=field in {"price", "face_value", "lot_size"})
                except MarketDataError:
                    missing_reason = f"Невалидное значение {legacy}={value} в legacy-кэше; не используется"
                    warnings.append(f"{ticker}/{field}: {missing_reason}")
                    value, quality = None, "incomplete"
                code = currency(code)
                if unit == "currency_per_security" and code is None:
                    unit = "unknown"
                    warnings.append(f"{ticker}/{field}: валюта неизвестна")
                observation = QuoteValue(listing_id=listing.id, field=field, value=value, unit=unit,
                                         currency=code, retrieved_at=retrieved, quality=quality,
                                         missing_reason=missing_reason,
                                         raw_market_time=raw_time)
                store._quote_values(observation)
                quotes.append(observation)
        fx = data.get("fx", {})
        if not isinstance(fx, dict) or not isinstance(fx.get("rates", {}), dict):
            raise MarketDataError("Некорректный валютный кэш")
        if fx.get("rates"):
            try:
                rate_date = date.fromisoformat(fx["date"])
            except (KeyError, TypeError, ValueError) as exc:
                raise MarketDataError("Курс без даты действия не импортируется; дату получения не подставлять") from exc
            retrieved = _retrieved(fx.get("updated"), warnings, "FX")
            for code, rate in fx["rates"].items():
                # The audited legacy parser already divides official Value by Nominal.
                if currency(code) == "RUB":
                    if rate != 1:
                        raise MarketDataError("Некорректный служебный курс RUB/RUB")
                    continue
                item = FxValue(code, "RUB", rate_date, rate, retrieved)
                store._fx_values(item)
                rates.append(item)
        if not quotes and not rates:
            raise MarketDataError("Нет данных для переноса")
        return MarketPreview(source, hashlib.sha256(raw).hexdigest(), store.version(), "legacy-cache:" + scope,
                             tuple(quotes), tuple(rates), tuple(warnings))


def apply_legacy_market(catalog, preview):
    store = MarketStore(catalog)
    if hashlib.sha256(preview.source.read_bytes()).hexdigest() != preview.source_sha256:
        raise MarketDataError("Исходник изменился; повторите предпросмотр")
    backup = catalog.backup()
    with catalog.transaction():
        if store.version() != preview.store_version:
            raise MarketDataError("Каталог или рыночные данные изменились; повторите предпросмотр")
        source = catalog.db.execute("SELECT * FROM data_source WHERE code=?", (preview.source_code,)).fetchone()
        if source is None:
            source_id = str(uuid4())
            catalog.db.execute("INSERT INTO data_source VALUES (?,?,?,?,?)",
                               (source_id, preview.source_code, "Сохранённый legacy-кэш (не проверен)", "legacy", "local_only"))
        else:
            if source["kind"] != "legacy" or source["access_status"] != "local_only":
                raise MarketDataError("Источник legacy-кэша изменён или отключён")
            source_id = source["id"]
        prior = catalog.db.execute("SELECT id FROM market_import WHERE source_id=? AND source_sha256=?",
                                   (source_id, preview.source_sha256)).fetchone()
        if prior:
            return backup, 0
        changed = store._save(source_id, latest=preview.quotes, fx=preview.fx)
        catalog.db.execute("INSERT INTO market_import VALUES (?,?,?,?,?,?)",
                           (str(uuid4()), source_id, preview.source_sha256, timestamp(store.clock(), optional=False),
                            "imported", json.dumps(preview.warnings, ensure_ascii=False)))
    return backup, changed
