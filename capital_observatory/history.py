"""Bounded daily history, explicit trading-date calendars and atomic checkpoints.

No weekday inference: a calendar describes TRADEDATE, including additional
sessions attributed to that date. It is operator-reviewed, never a licence grant.
"""
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
import json

from capital_observatory.catalog import text_field
from capital_observatory.market_data import DailyValue, QuoteValue, MarketDataError, timestamp
from capital_observatory.moex import (
    MoexError, HISTORY_COLUMNS, _document, _rows, _number, history_url,
)
from capital_observatory.sync import task_key

MOSCOW = timezone(timedelta(hours=3))
MAX_DAYS = 3660


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _day(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError()
        return parsed
    except (TypeError, ValueError) as exc:
        raise MarketDataError("Нужна дата YYYY-MM-DD") from exc


def calendar_from_json(payload):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result
    try:
        if len(payload) > 2_000_000:
            raise ValueError("size")
        data = json.loads(payload, object_pairs_hook=unique)
        if not isinstance(data, dict) or set(data) != {"base_version", "entries"}:
            raise ValueError("shape")
        return data
    except (ValueError, TypeError, RecursionError) as exc:
        raise MarketDataError("Неверный JSON календаря истории") from exc


@dataclass(frozen=True)
class CalendarPreview:
    base_version: int
    # Serialized canonical JSON prevents mutation after preview.
    configuration_json: str
    database_version: tuple[int, str]


class HistorySettings:
    def __init__(self, catalog, *, clock):
        if catalog.schema_version < 7:
            raise MarketDataError("История требует явной миграции до v7 с backup")
        self.catalog, self.db, self.clock = catalog, catalog.db, clock

    def configuration(self):
        row = self.db.execute("SELECT * FROM history_calendar_revision ORDER BY version DESC LIMIT 1").fetchone()
        return {"base_version": row["version"], "entries": json.loads(row["configuration_json"])} if row else {
            "base_version": 0, "entries": []}

    def preview(self, data):
        if (not isinstance(data, dict) or set(data) != {"base_version", "entries"} or type(data["base_version"]) is not int
                or data["base_version"] != self.configuration()["base_version"]
                or not isinstance(data["entries"], list) or len(data["entries"]) > 1000):
            raise MarketDataError("Неверный или устаревший календарь; повторите preview")
        listings = {x.id: x for x in self.catalog.listings()}
        entries, seen = [], set()
        for entry in data["entries"]:
            if not isinstance(entry, dict) or set(entry) != {
                    "listing_id", "market", "board", "start_date", "calendar_from", "calendar_till",
                    "sessions", "evidence", "confirmed_by"}:
                raise MarketDataError("Неверные поля календаря")
            if any(not isinstance(value, str) for key, value in entry.items() if key != "sessions"):
                raise MarketDataError("Поля календаря кроме sessions должны быть строками")
            listing = listings.get(entry["listing_id"])
            if (listing is None or listing.venue != "MOEX" or listing.board != entry["board"]
                    or entry["market"] not in {"shares", "bonds"} or listing.id in seen):
                raise MarketDataError("Неверный/повторный листинг или режим календаря")
            seen.add(listing.id)
            lo, hi, start = (_day(entry[k]) for k in ("calendar_from", "calendar_till", "start_date"))
            if not lo <= start <= hi or (hi - lo).days >= MAX_DAYS:
                raise MarketDataError("Календарь должен покрывать начало; предел 3660 дней")
            for field in ("evidence", "confirmed_by"):
                text_field(entry[field], field)
            if not isinstance(entry["sessions"], list) or len(entry["sessions"]) > MAX_DAYS:
                raise MarketDataError("Неверные сессии")
            sessions, dates = [], set()
            for session in entry["sessions"]:
                if not isinstance(session, dict) or set(session) != {"date", "final_after"}:
                    raise MarketDataError("Нужны TRADEDATE и final_after с учётом задержки публикации")
                day = _day(session["date"])
                try:
                    final = datetime.fromisoformat(session["final_after"])
                    normalized = timestamp(final, optional=False)
                except (TypeError, ValueError) as exc:
                    raise MarketDataError("Неверная граница публикации") from exc
                if not lo <= day <= hi or day in dates or final.astimezone(MOSCOW).date() < day:
                    raise MarketDataError("Неверная/повторная торговая дата")
                dates.add(day)
                sessions.append({"date": day.isoformat(), "final_after": normalized})
            entries.append({**entry, "sessions": sorted(sessions, key=lambda x: x["date"])})
        return CalendarPreview(data["base_version"], _json(sorted(entries, key=lambda x: x["listing_id"])),
                               self.catalog._database_version())

    def apply(self, preview):
        backup = self.catalog.backup()
        with self.catalog.transaction():
            if (preview.database_version != self.catalog._database_version()
                    or preview.base_version != self.configuration()["base_version"]):
                raise MarketDataError("БД изменилась; повторите preview календаря")
            self.db.execute("INSERT INTO history_calendar_revision VALUES (?,?,?)", (
                preview.base_version + 1, timestamp(self.clock()), preview.configuration_json))
        return preview.base_version + 1, backup

    def ranges(self):
        return [dict(r) for r in self.db.execute(
            "SELECT h.*,m.checked_at FROM history_range h JOIN market_result m USING(run_id,task_key) "
            "ORDER BY m.checked_at,h.rowid")]

    def prepare(self, plan, now, *, bounds=None, recheck=False):
        """Called inside acquire's write transaction, freezes calendar and range."""
        config = self.configuration()
        entry = next((e for e in config["entries"] if e["listing_id"] == plan.request.target), None)
        if entry is None:
            raise MarketDataError("history_calendar_missing")
        for candidate in plan.candidates:
            m = candidate.mapping
            if (candidate.adapter_code, m.market, m.board, m.semantics) != (
                    "moex", entry["market"], entry["board"], "close"):
                raise MarketDataError("history_calendar_mapping")
        today = now.astimezone(MOSCOW).date()
        first, end = bounds if bounds else (_day(entry["start_date"]), today)
        if (type(first) is not date or type(end) is not date or first > end or end > today
                or (end - first).days >= MAX_DAYS):
            raise MarketDataError("history_range_invalid")
        if not _day(entry["calendar_from"]) <= first <= end <= _day(entry["calendar_till"]):
            raise MarketDataError("history_calendar_incomplete")
        candidate = plan.candidates[0]
        covered = self.db.execute("SELECT h.from_date,h.confirmed_through,c.configuration_json FROM history_range h "
            "JOIN history_calendar_revision c ON c.version=h.calendar_version "
            "WHERE h.task_key=? AND h.source_id=? AND h.mapping_json=? AND h.adapter_version=? "
            "AND h.confirmed_through IS NOT NULL ORDER BY h.from_date", (
                task_key(plan.request), candidate.source_id,
                _json(asdict(candidate.mapping)), candidate.adapter_version)).fetchall()
        cursor = first
        if not recheck:
            for row in covered:
                lo, hi = _day(row["from_date"]), _day(row["confirmed_through"])
                old = next(e for e in json.loads(row["configuration_json"]) if e["listing_id"] == entry["listing_id"])
                def schedule(calendar):
                    return {s["date"]: s["final_after"] for s in calendar["sessions"] if lo <= _day(s["date"]) <= hi}
                if (not _day(entry["calendar_from"]) <= lo <= hi <= _day(entry["calendar_till"])
                        or (old["market"], old["board"]) != (entry["market"], entry["board"])
                        or schedule(old) != schedule(entry)):
                    continue
                if lo <= cursor <= hi:
                    cursor = hi + timedelta(days=1)
        if bounds:
            # One explicit bounded chunk per invocation. Same bounds resume after
            # restart; a complete range rechecks its last day idempotently.
            start = min(cursor, end)
            till = min(end, start + timedelta(days=30))
        else:
            # Re-read seven days for late corrections, plus all missed dates.
            start = max(first, min(cursor, end) - timedelta(days=6))
            till = end
        return {"calendar_version": config["base_version"], "calendar": entry,
                "from_date": start.isoformat(), "till_date": till.isoformat(),
                "requested_till": end.isoformat()}


@dataclass(frozen=True)
class HistoryContinuation:
    job: object


class HistoryDownload:
    """One request per queue job. No nested queue or I/O outside the access gate."""
    def __init__(self, item, catalog, transport, clock, version):
        self.item, self.transport, self.clock, self.version = item, transport, clock, version
        m = item.candidate.mapping
        self.listing = replace(next(x for x in catalog.listings() if x.id == m.target),
                               symbol=m.external_id, venue=m.venue, board=m.board)
        self.plan = item.history
        self.lo, self.hi = _day(self.plan["from_date"]), _day(self.plan["till_date"])
        self.sessions = {s["date"]: s["final_after"] for s in self.plan["calendar"]["sessions"]
                         if self.lo <= _day(s["date"]) <= self.hi}
        self.rows, self.total, self.size = (), None, None

    def job(self, start=0):
        from capital_observatory.refresh import DownloadJob
        from capital_observatory.request_queue import RequestJob
        m = self.item.candidate.mapping
        url = history_url(self.listing, m.market, from_date=self.lo, till_date=self.hi, start=start)
        def load(timeout):
            document = _document(self.transport.get(url, timeout=timeout))
            now = self.clock()
            cursor = _rows(document, "history.cursor", {"INDEX", "TOTAL", "PAGESIZE"})
            if len(cursor) != 1 or any(type(cursor[0][k]) is not int for k in ("INDEX", "TOTAL", "PAGESIZE")):
                raise MoexError("history_cursor")
            index, total, size = (cursor[0][k] for k in ("INDEX", "TOTAL", "PAGESIZE"))
            if (index != start or not 0 <= total <= (self.hi - self.lo).days + 1 or not 0 < size <= 100
                    or self.total is not None and (total, size) != (self.total, self.size)):
                raise MoexError("history_cursor_changed")
            required = set(HISTORY_COLUMNS) | ({"TRADINGSESSION"} if m.market == "shares" else set())
            rows = _rows(document, "history", required)
            if len(rows) != min(size, total - start) or total == 0 and self.sessions:
                raise MoexError("history_incomplete")
            staged = []
            previous = self.rows[-1].session_date if self.rows else None
            for row in rows:
                day = _day(row["TRADEDATE"])
                if (row["SECID"] != m.external_id or row["BOARDID"] != m.board
                        or m.market == "shares" and (type(row.get("TRADINGSESSION")) is not int or row["TRADINGSESSION"] != 3)
                        or not self.lo <= day <= self.hi or day.isoformat() not in self.sessions
                        or previous is not None and day <= previous):
                    raise MoexError("history_key_or_calendar")
                value = _number(row["CLOSE"], "price")
                finality = "confirmed" if timestamp(now) >= self.sessions[day.isoformat()] else "preliminary"
                staged.append(DailyValue(QuoteValue(listing_id=m.target, field="price", value=value,
                    unit=m.unit, currency=m.currency or None, market_date=day, retrieved_at=now,
                    quality="verified" if value is not None else "incomplete",
                    missing_reason="MOEX CLOSE отсутствует" if value is None else None), day, finality))
                previous = day
            collected = self.rows + tuple(staged)
            if start + len(rows) < total:
                # Mutate only after a successfully parsed page. Retrying a failed
                # GET/page never appends twice, and no partial page reaches SQLite.
                self.rows, self.total, self.size = collected, total, size
                return HistoryContinuation(self.job(start + len(rows)))
            observed_days = {q.session_date.isoformat() for q in collected}
            # Missing scheduled dates are explicit incompleteness, not proof of a
            # closed exchange or a licence to advance the checkpoint.
            if observed_days != set(self.sessions):
                raise MoexError("history_missing_sessions")
            from capital_observatory.market_results import DownloadResult
            return (DownloadResult(mapping=m, adapter_version=self.version, checked_at=now,
                daily=collected, failures=self.item.failures, history_range=self.plan,
                correction_reason="MOEX daily close: повторная проверка того же источника/режима" if collected else None),)
        return DownloadJob((self.item,), RequestJob("moex", url, load))


def validate_range(result, frozen):
    """Writer verifies the frozen calendar independently of adapter assertions."""
    if result.history_range != frozen or result.mapping.dataset != "daily" or result.latest or result.fx:
        raise MarketDataError("Результат не соответствует диапазону запуска")
    lo, hi = _day(frozen["from_date"]), _day(frozen["till_date"])
    sessions = {s["date"]: s["final_after"] for s in frozen["calendar"]["sessions"]
                if lo <= _day(s["date"]) <= hi}
    if {x.session_date.isoformat() for x in result.daily} != set(sessions):
        raise MarketDataError("Неполный диапазон истории")
    confirmed = hi
    for item in result.daily:
        expected = "confirmed" if timestamp(item.quote.retrieved_at) >= sessions[item.session_date.isoformat()] else "preliminary"
        if item.finality != expected:
            raise MarketDataError("Неверная finality по календарю публикации")
        if expected != "confirmed" or item.quote.value is None:
            confirmed = min(confirmed, item.session_date - timedelta(days=1))
    return confirmed.isoformat() if confirmed >= lo else None
