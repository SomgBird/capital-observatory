"""MOEX ISS snapshot boundary. No database, scheduling or financial calculations.

Official contracts and deliberately conservative date semantics: docs/MOEX_ISS.md.
HTTP-only is an explicit owner decision (ADR 0006). No TLS context is created.
"""
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from decimal import Decimal
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from capital_observatory.market_data import (
    MarketDataError, QuoteValue, currency, exact_number, timestamp,
)


BASE_URL = "http://iss.moex.com/iss/"
MAX_BYTES = 2_000_000


class MoexError(MarketDataError):
    """Provider/contract failure; never means an empty successful snapshot."""


class MoexHttpError(MoexError):
    def __init__(self, status, retry_after=None):
        self.status = status
        self.retry_after = retry_after
        reason = {403: "доступ запрещён; остановить обращения к источнику",
                  429: "ограничение частоты; требуется пауза провайдера"}.get(status, "ошибка ответа")
        super().__init__(f"MOEX HTTP {status}: {reason}")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Reject HTTP redirects too: no host switching or implicit TLS upgrade.
        raise MoexError("MOEX: перенаправление запрещено; разрешён только исходный HTTP URL")


class HttpTransport:
    """One bounded GET, no retries. Shared pacing/pause belongs to MD-04.

    Not called by startup, UI or local database reads. Constructor injection
    permits network-free contract tests. Do not use for authenticated feeds.
    """
    def __init__(self, *, timeout=12, opener=None):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
            raise MoexError("MOEX: timeout должен быть в диапазоне (0, 60] секунд")
        self.timeout = timeout
        self.opener = opener if opener is not None else build_opener(_NoRedirect())

    def get(self, url):
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.netloc != "iss.moex.com"
                or not parsed.path.startswith("/iss/") or parsed.fragment
                or ".." in parsed.path or "\\" in url or any(ord(c) < 32 for c in url)):
            raise MoexError("MOEX: разрешён только HTTP к iss.moex.com/iss/ без credentials и redirect")
        request = Request(url, headers={"Accept": "application/json", "User-Agent": "CapitalObservatory/0.1"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                if response.status != 200:
                    raise MoexHttpError(response.status, response.headers.get("Retry-After"))
                if response.geturl() != url:
                    raise MoexError("MOEX: адрес ответа изменился")
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type not in {"application/json", "text/json"}:
                    raise MoexError("MOEX: ожидался JSON, получен другой Content-Type")
                payload = response.read(MAX_BYTES + 1)
                if len(payload) > MAX_BYTES:
                    raise MoexError("MOEX: превышен допустимый размер ответа")
                return payload
        except HTTPError as exc:
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            exc.close()
            raise MoexHttpError(exc.code, retry_after) from exc
        except (URLError, OSError, TimeoutError) as exc:
            raise MoexError("MOEX: не удалось получить HTTP-ответ (сеть/таймаут)") from exc


@dataclass(frozen=True)
class FieldOrigin:
    field: str
    block: str
    column: str


@dataclass(frozen=True)
class MoexSnapshot:
    listing_id: str
    latest: tuple[QuoteValue, ...]
    origins: tuple[FieldOrigin, ...]
    warnings: tuple[str, ...]
    transport: str = "http"
    source_access_status: str = "unverified"


def _target(listing, market):
    if market not in {"shares", "bonds"}:
        raise MoexError("MOEX: рынок shares/bonds должен быть указан явно")
    if listing.venue != "MOEX" or not listing.id:
        raise MoexError("MOEX: требуется существующий листинг MOEX")
    for value in (listing.board, listing.symbol):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value):
            raise MoexError("MOEX: требуется явный код инструмента и режима торгов")


def snapshot_url(listing, market):
    _target(listing, market)
    path = f"engines/stock/markets/{market}/boards/{listing.board}/securities/{listing.symbol}.json"
    return BASE_URL + path + "?" + urlencode({"iss.meta": "off", "iss.only": "securities,marketdata"})


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MoexError("MOEX: повтор ключа JSON")
        result[key] = value
    return result


def _reject_constant(value):
    raise MoexError("MOEX: нечисловая константа JSON")


def _rows(document, name, required):
    block = document.get(name)
    if not isinstance(block, dict):
        raise MoexError(f"MOEX: отсутствует блок {name}")
    columns, rows = block.get("columns"), block.get("data")
    if (not isinstance(columns, list) or not columns
            or any(not isinstance(c, str) or not c for c in columns)
            or len(set(columns)) != len(columns) or not set(required).issubset(columns)
            or not isinstance(rows, list)):
        raise MoexError(f"MOEX: изменена схема блока {name}")
    result = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise MoexError(f"MOEX: длина строки не соответствует columns в {name}")
        result.append(dict(zip(columns, row, strict=True)))
    return result


def _single(rows, listing, block):
    if not rows:
        raise MoexError(f"MOEX: пустой блок {block}; отсутствие нового факта не подтверждено")
    if (len(rows) != 1 or rows[0]["SECID"] != listing.symbol
            or rows[0]["BOARDID"] != listing.board):
        raise MoexError(f"MOEX: несовпадение/повтор SECID+BOARDID в {block}")
    return rows[0]


def _number(value, field):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise MoexError(f"MOEX: {field} должен быть числом JSON или null")
    try:
        number = Decimal(exact_number(value, minimum=None if field == "yield_pct" else 0,
                                      strictly_positive=field in {"price", "face_value", "lot_size"}))
    except MarketDataError as exc:
        raise MoexError(f"MOEX: недопустимое значение {field}") from exc
    if field == "lot_size" and number != number.to_integral_value():
        raise MoexError("MOEX: размер лота должен быть целым числом бумаг")
    return number


def parse_snapshot(payload, listing, market, *, retrieved_at):
    """Decode a single board/security response; never persist or invent dates.

    LAST lacks a complete trade date in the checked current-data contract.
    Preserve the value as incomplete, not as today's price. PREVPRICE can use
    its own PREVDATE. Do not manufacture a daily close from either field.
    """
    _target(listing, market)
    timestamp(retrieved_at, optional=False)
    if not isinstance(payload, bytes) or len(payload) > MAX_BYTES:
        raise MoexError("MOEX: ожидался ограниченный JSON в bytes")
    try:
        document = json.loads(payload.decode("utf-8-sig"), parse_float=Decimal,
                              parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise MoexError("MOEX: невалидный UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise MoexError("MOEX: корень JSON должен быть объектом")
    sec_columns = {"SECID", "BOARDID", "PREVPRICE", "PREVDATE", "CURRENCYID", "LOTSIZE"}
    if market == "bonds":
        sec_columns |= {"FACEVALUE", "FACEUNIT", "ACCRUEDINT"}
    sec = _single(_rows(document, "securities", sec_columns), listing, "securities")
    md_columns = {"SECID", "BOARDID", "LAST", "TIME", "SYSTIME", "UPDATETIME"}
    if market == "bonds":
        md_columns.add("YIELD")
    md = _single(_rows(document, "marketdata", md_columns), listing, "marketdata")
    try:
        settlement = currency(sec["CURRENCYID"])
        face_currency = currency(sec.get("FACEUNIT"))
    except MarketDataError as exc:
        raise MoexError("MOEX: неизвестный формат валюты") from exc
    raw = {key: md[key] for key in ("TIME", "UPDATETIME", "SYSTIME")}
    if "SETTLEDATE" in sec:
        raw["SETTLEDATE"] = sec["SETTLEDATE"]
    if any(value is not None and (not isinstance(value, str) or len(value) > 100)
           for value in raw.values()):
        raise MoexError("MOEX: некорректные поля времени")
    quotes, origins, warnings = [], [], []

    def add(field, block, column, *, unit, code=None, market_date=None):
        value = _number((sec if block == "securities" else md)[column], field)
        if code is None and unit == "currency_per_security":
            unit = "unknown"
        quality = "verified" if value is not None and market_date and unit != "unknown" else "incomplete"
        quotes.append(QuoteValue(listing_id=listing.id, field=field, value=value, unit=unit,
                                 currency=code, market_date=market_date, retrieved_at=retrieved_at,
                                 quality=quality, missing_reason=f"MOEX {block}.{column}=null" if value is None else None,
                                 raw_market_time=json.dumps(raw, ensure_ascii=False, sort_keys=True)))
        origins.append(FieldOrigin(field, block, column))
        if value is not None and quality == "incomplete":
            warnings.append(f"{field}: дата рыночного наблюдения или единица не подтверждена")

    price_column, price_block, price_date = "LAST", "marketdata", None
    if md["LAST"] is None:
        price_column, price_block = "PREVPRICE", "securities"
        if sec["PREVDATE"] is not None:
            try:
                if not isinstance(sec["PREVDATE"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sec["PREVDATE"]):
                    raise ValueError("Expected YYYY-MM-DD")
                price_date = date.fromisoformat(sec["PREVDATE"])
            except (TypeError, ValueError) as exc:
                raise MoexError("MOEX: некорректный PREVDATE") from exc
            # ISS stock dates are Moscow calendar dates, including UTC midnight boundaries.
            if price_date > retrieved_at.astimezone(timezone(timedelta(hours=3))).date():
                raise MoexError("MOEX: PREVDATE позже получения ответа")
        warnings.append("LAST отсутствует; использован PREVPRICE со своей датой, это не daily close")
    add("price", price_block, price_column,
        unit="percent_of_face" if market == "bonds" else "currency_per_security",
        code=None if market == "bonds" else settlement, market_date=price_date)
    add("lot_size", "securities", "LOTSIZE", unit="securities_per_lot")
    if market == "bonds":
        add("face_value", "securities", "FACEVALUE", unit="currency_per_security", code=face_currency)
        add("accrued_interest", "securities", "ACCRUEDINT", unit="currency_per_security", code=settlement)
        add("yield_pct", "marketdata", "YIELD", unit="percent_per_year")
    return MoexSnapshot(listing.id, tuple(quotes), tuple(origins), tuple(warnings))


class MoexAdapter:
    def __init__(self, transport, *, clock):
        self.transport, self.clock = transport, clock

    def snapshot(self, listing, market):
        payload = self.transport.get(snapshot_url(listing, market))
        return parse_snapshot(payload, listing, market, retrieved_at=self.clock())
