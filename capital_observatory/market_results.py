"""Validated local results and explainable selection (MD-06), without network I/O.

The adapter must validate HTTP/schema/pagination before constructing a result.
This boundary verifies identity, units and dates against the frozen run plan.
Receipts retain the exact post-merge selection, not an intraday price series.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json

from capital_observatory.market_data import (
    DailyValue, FxValue, MarketDataError, MarketStore, QuoteValue, timestamp, text_field,
)
from capital_observatory.source_routing import (
    SourceMapping, RoutingError, plan_from_dict,
)
from capital_observatory.sync import RefreshCoordinator, task_key


@dataclass(frozen=True, kw_only=True)
class DownloadResult:
    mapping: SourceMapping
    adapter_version: str
    checked_at: datetime
    latest: tuple[QuoteValue, ...] = ()
    daily: tuple[DailyValue, ...] = ()
    fx: tuple[FxValue, ...] = ()
    failures: tuple[str, ...] = ()
    no_change_reason: str | None = None
    correction_reason: str | None = None
    history_range: dict | None = None


@dataclass(frozen=True)
class ObservationSelection:
    configuration_version: int
    selected_source_id: str
    actual_source_id: str | None
    run_id: str | None
    checked_at: str | None
    fallback_reason: str | None
    observations: tuple[dict, ...]
    warnings: tuple[str, ...]
    last_status: str | None = None
    error_code: str | None = None


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class MarketResults:
    def __init__(self, catalog, registry=None, *, clock=None, coordinator=None):
        if catalog.schema_version < 5:
            raise MarketDataError("Для результатов нужна явная миграция до v5 с backup")
        self.catalog, self.db = catalog, catalog.db
        self.coordinator = coordinator or RefreshCoordinator(catalog, registry, clock=clock)
        if self.coordinator.catalog is not catalog:
            raise MarketDataError("Writer и coordinator должны использовать одну БД/транзакцию")
        self.router = self.coordinator.router
        self.store = MarketStore(catalog, clock=self.coordinator.clock)

    def _quote(self, quote, request, checked_at):
        if not isinstance(quote, QuoteValue):
            raise MarketDataError("Ожидалось типизированное наблюдение")
        self.store._quote_values(quote)
        if quote.listing_id != request.target:
            raise MarketDataError("Наблюдение другого листинга")
        if quote.field == "price" and (quote.unit, quote.currency or "") != (request.unit, request.currency):
            raise MarketDataError("Единица или валюта цены отличается от маршрута")
        listing = next(i for i in self.catalog.listings() if i.id == request.target)
        instrument = next(i for i in self.catalog.instruments() if i.id == listing.instrument_id)
        expected = {"face_value": instrument.face_currency,
                    "accrued_interest": listing.settlement_currency,
                    "turnover": listing.trading_currency or listing.settlement_currency}.get(quote.field)
        if expected and quote.currency != expected:
            raise MarketDataError("Валюта поля отличается от явной валюты каталога")
        received = timestamp(quote.retrieved_at, optional=False)
        if received > timestamp(checked_at):
            raise MarketDataError("Получение позже завершения проверки")
        # Calendar dates are not timestamps. UTC+14 is the maximum civil offset;
        # adapters additionally enforce the actual exchange calendar (MOEX +03).
        latest_day = quote.retrieved_at.astimezone(timezone(timedelta(hours=14))).date()
        if quote.market_date and quote.market_date > latest_day:
            raise MarketDataError("Рыночная дата из будущего")

    def _validate(self, result, plan, started_at):
        if not isinstance(result, DownloadResult):
            raise MarketDataError("Ожидался DownloadResult")
        if not isinstance(result.mapping, SourceMapping):
            raise MarketDataError("Нужен явный SourceMapping")
        if any(type(v) is not tuple for v in (result.latest, result.daily, result.fx, result.failures)):
            raise MarketDataError("Наборы результата должны быть неизменяемыми tuple")
        candidate = plan.select(result.failures)
        if (result.mapping, result.adapter_version) != (candidate.mapping, candidate.adapter_version):
            raise MarketDataError("Результат не соответствует mapping/версии зафиксированного адаптера")
        checked = timestamp(result.checked_at, optional=False)
        if not started_at <= checked <= timestamp(self.coordinator.clock()):
            raise MarketDataError("Время проверки вне текущего запуска")
        # An offline result is not permission to call an unverified provider.
        # Disabled access and durable 403/429 must not be bypassed as fallback.
        for item in plan.candidates[:len(result.failures) + 1]:
            source = self.db.execute("SELECT access_status FROM data_source WHERE id=?", (item.source_id,)).fetchone()
            if source is None or source[0] == "disabled":
                raise MarketDataError("Источник отключён")
            state = self.db.execute("SELECT * FROM sync_provider_state WHERE provider=?", (item.adapter_code,)).fetchone()
            if state and (state["blocked"] or (state["last_http_status"] == 429 and
                    state["next_allowed_at"] and state["next_allowed_at"] > checked)):
                raise MarketDataError("Сохранённое ограничение доступа/429 запрещает резерв")
        request = plan.request
        if request.dataset not in {"latest", "daily", "fx"}:
            raise MarketDataError("Хранилище этого набора ещё не реализовано")
        batches = {"latest": result.latest, "daily": result.daily, "fx": result.fx}
        if any(values for name, values in batches.items() if name != request.dataset):
            raise MarketDataError("В результате смешаны разные наборы")
        values = batches[request.dataset]
        if result.no_change_reason is not None:
            text_field(result.no_change_reason, "no_change_reason")
            if values or result.correction_reason:
                raise MarketDataError("Подтверждение отсутствия новых данных не содержит наблюдений/исправлений")
        elif not values and result.history_range is None:
            raise MarketDataError("Пустой ответ не является успешной проверкой")
        if len(values) > 10000:
            raise MarketDataError("Превышен охват одной записи результата")
        if result.correction_reason is not None:
            text_field(result.correction_reason, "correction_reason")
        for item in result.latest:
            self._quote(item, request, result.checked_at)
        if result.latest and "price" not in {q.field for q in result.latest}:
            raise MarketDataError("В снимке нет обязательного поля price (null требует причины)")
        for item in result.daily:
            if not isinstance(item, DailyValue) or item.quote.field != "price":
                raise MarketDataError("Daily контракт MD-06 поддерживает только close цены")
            if item.quote.market_date != item.session_date:
                raise MarketDataError("Daily требует явную дату сессии")
            self._quote(item.quote, request, result.checked_at)
        for item in result.fx:
            if not isinstance(item, FxValue):
                raise MarketDataError("Ожидался типизированный курс")
            self.store._fx_values(item)
            if f"{item.base_currency}/{item.quote_currency}" != request.target:
                raise MarketDataError("FX другой пары")
            received = timestamp(item.retrieved_at, optional=False)
            if received > checked or item.rate_date > item.retrieved_at.astimezone(timezone(timedelta(hours=14))).date():
                raise MarketDataError("FX из будущего")
        return candidate

    def _stored(self, request, source_id, result):
        if request.dataset == "latest":
            return tuple(asdict(q) for q in self.store.latest()
                         if q.source_id == source_id and q.quote.listing_id == request.target)
        if request.dataset == "daily":
            keys = {(q.session_date, q.quote.field) for q in result.daily}
            return tuple(asdict(q) for q in self.store.daily() if q.source_id == source_id and
                         q.quote.listing_id == request.target and (q.session_date, q.quote.field) in keys)
        dates = {q.rate_date for q in result.fx}
        return tuple(asdict(q) for q in self.store.fx_rates() if q.source_id == source_id and
                     f"{q.fx.base_currency}/{q.fx.quote_currency}" == request.target and q.fx.rate_date in dates)

    def commit(self, token, request, result):
        """All validation/merge/receipt/status writes share the fenced transaction.

        Validation failure leaves the task pending and facts untouched; executor
        must record an explicit error with reject(). Database failures propagate.
        """
        key = task_key(request)
        # Peek only to choose the coordinator status. Validation happens again
        # under its write lock and uses the saved plan, never a caller's plan.
        if not isinstance(result, DownloadResult):
            raise MarketDataError("Ожидался DownloadResult")
        receipt = {}

        def apply(db):
            run = self.coordinator._owned(token, self.coordinator._now())
            task = db.execute("SELECT * FROM sync_task WHERE run_id=? AND task_key=?", (run["id"], key)).fetchone()
            plan = plan_from_dict(json.loads(task["plan_json"]))
            candidate = self._validate(result, plan, run["started_at"])
            frozen_history = json.loads(task["plan_json"]).get("history")
            confirmed = None
            if frozen_history is not None or result.history_range is not None:
                from capital_observatory.history import validate_range
                if frozen_history is None or result.history_range is None or result.no_change_reason:
                    raise MarketDataError("Нужен сохранённый диапазон и полный результат истории")
                confirmed = validate_range(result, frozen_history)
            warnings = []
            if result.no_change_reason:
                previous = self._compatible_receipt(plan, source_id=candidate.source_id)
                if previous is None:
                    raise MarketDataError("Без прежнего совместимого результата нельзя подтвердить unchanged")
                observations = json.loads(previous["observations_json"])
                warnings = json.loads(previous["warnings_json"]) + [result.no_change_reason]
                changed = 0
            else:
                changed = self.store._save(candidate.source_id, latest=result.latest, daily=result.daily,
                                           fx=result.fx, correction_reason=result.correction_reason)
                stored = self._stored(request, candidate.source_id, result)
                for item in stored:
                    if "quote" in item:
                        self._quote(QuoteValue(**item["quote"]), request, result.checked_at)
                observations = json.loads(_json(stored))
                if not observations and frozen_history is None:
                    raise MarketDataError("Результат не содержит сохранённых наблюдений")
                # Compare submitted fields against post-merge fields: retain old
                # values with their own dates, never silently fill from another API.
                for q in observations:
                    value = q.get("quote", q.get("fx"))
                    if value.get("quality") != "verified" or value.get("value", value.get("rate")) is None:
                        warnings.append("Неполные/непроверенные данные; отсутствующее значение не равно нулю")
                    if q.get("finality") == "preliminary":
                        warnings.append("Дневные данные предварительные")
                if result.latest:
                    incoming = {q.field: json.loads(_json(asdict(q))) for q in result.latest}
                    if any(q["quote"] != incoming.get(q["quote"]["field"]) for q in observations):
                        warnings.append("Сохранены прежние поля со своими датами/качеством")
                    dates = {(q["quote"]["observed_at"], q["quote"]["market_date"]) for q in observations}
                    if len(dates) > 1:
                        warnings.append("Смешанные или неизвестные даты полей; совместимость оценки не подтверждена")
                elif result.daily:
                    incoming = {(q.session_date.isoformat(), q.quote.field): json.loads(_json(asdict(q))) for q in result.daily}
                    if any(q["quote"] != incoming[(q["session_date"], q["quote"]["field"])]["quote"] or
                           q["finality"] != incoming[(q["session_date"], q["quote"]["field"])]["finality"] for q in observations):
                        warnings.append("Сохранены прежние дневные значения/подтверждённый close")
                elif result.fx:
                    incoming = {q.rate_date.isoformat(): json.loads(_json(asdict(q))) for q in result.fx}
                    if any(q["fx"] != incoming[q["fx"]["rate_date"]] for q in observations):
                        warnings.append("Сохранены прежние курсы со своими датами/качеством")
                if frozen_history is not None:
                    if not observations:
                        warnings.append("Подтверждённый календарём диапазон без торговых дат; цены не изменены")
                    if frozen_history["till_date"] < frozen_history["requested_till"]:
                        warnings.append("Backfill сохранён частично; повторите команду для следующего диапазона")
            # Preserve provenance even when merge was an idempotent no-op.
            db.execute("INSERT INTO market_result VALUES (?,?,?,?,?,?,?,?)",
                       (run["id"], key, candidate.source_id, timestamp(result.checked_at),
                        _json(result.failures), _json(observations), _json(sorted(set(warnings))), result.correction_reason))
            if frozen_history is not None:
                db.execute("INSERT INTO history_range VALUES (?,?,?,?,?,?,?,?,?)", (
                    run["id"], key, candidate.source_id, frozen_history["calendar_version"],
                    frozen_history["from_date"], frozen_history["till_date"], confirmed,
                    _json(asdict(candidate.mapping)), candidate.adapter_version))
            receipt.update(run_id=run["id"], changed=changed)
            return "updated" if changed else "unchanged"

        if not isinstance(result.mapping, SourceMapping):
            raise MarketDataError("Нужен явный SourceMapping")
        self.coordinator.record(token, key, status="unchanged" if result.no_change_reason else "updated",
                                source_id=result.mapping.source_id, failures=result.failures, apply=apply)
        return receipt

    def reject(self, token, request, code):
        text_field(code, "error_code", pattern=r"[A-Za-z0-9_.:-]{1,100}")
        self.coordinator.record(token, task_key(request), status="error", error_code=code)

    def history(self):
        """Small read-only diagnostic view; includes failed attempts without receipts."""
        with self.catalog.transaction(write=False):
            rows = self.db.execute(
                "SELECT t.*,m.failures_json,m.warnings_json,r.configuration_version,r.started_at "
                "FROM sync_task t JOIN sync_run r ON r.id=t.run_id "
                "LEFT JOIN market_result m USING(run_id,task_key) ORDER BY r.started_at DESC,t.task_key")
            result = []
            for row in rows:
                request = json.loads(row["request_json"])
                plan = json.loads(row["plan_json"] or "null")
                result.append({"run_id": row["run_id"], "request": request,
                               "configuration_version": row["configuration_version"],
                               "selected_source_id": plan["candidates"][0]["source_id"] if plan else None,
                               "actual_source_id": row["source_id"], "status": row["status"],
                               "error_code": row["error_code"], "finished_at": row["finished_at"],
                               "fallback_reason": "temporary_unavailable" if json.loads(row["failures_json"] or "[]") else None,
                               "warnings": json.loads(row["warnings_json"] or "[]")})
            return tuple(result)

    def _compatible_receipt(self, plan, *, source_id=None):
        return next(self._compatible_receipts(plan, source_id=source_id), None)

    def _compatible_receipts(self, plan, *, source_id=None):
        rows = self.db.execute(
            "SELECT m.*,t.plan_json FROM market_result m JOIN sync_task t USING(run_id,task_key) "
            "JOIN sync_run r ON r.id=m.run_id WHERE m.task_key=? "
            "ORDER BY r.started_at DESC,t.finished_at DESC,m.rowid DESC", (task_key(plan.request),))
        for row in rows:
            old = plan_from_dict(json.loads(row["plan_json"]))
            failures = tuple(json.loads(row["failures_json"]))
            actual = old.select(failures)
            if source_id is not None and actual.source_id != source_id:
                continue
            # A new policy may reuse primary facts only when their full mapping
            # and adapter contract still agree. Never infer fallback from absence.
            if (actual.mapping == plan.candidates[0].mapping and actual.adapter_version == plan.candidates[0].adapter_version
                    and actual.adapter_code == plan.candidates[0].adapter_code):
                yield row
            elif (old.fallback_on == plan.fallback_on and failures and
                    old.candidates[:len(failures) + 1] == plan.candidates[:len(failures) + 1]):
                yield row

    def read(self, request, *, version=None, run_id=None):
        """Read only; current policy or the immutable result of a specified run.

        Unattributed legacy fields remain available through MarketStore/UI. They
        are not silently promoted to a provider's snapshot/close contract here.
        """
        if run_id is not None and version is not None:
            raise MarketDataError("Укажите либо версию политики, либо исторический запуск")
        with self.catalog.transaction(write=False):
            if run_id is not None:
                task = self.db.execute("SELECT * FROM sync_task WHERE run_id=? AND task_key=?",
                                       (run_id, task_key(request))).fetchone()
                if task is None or not task["plan_json"]:
                    raise MarketDataError("Нет сохранённого маршрута этого запуска/набора")
                plan = plan_from_dict(json.loads(task["plan_json"]))
                row = self.db.execute("SELECT * FROM market_result WHERE run_id=? AND task_key=?",
                                      (run_id, task_key(request))).fetchone()
            else:
                plan = self.router._resolve(request, self.router._configuration(version))
                row = self._compatible_receipt(plan)
                task = self.db.execute("SELECT * FROM sync_dataset_state WHERE task_key=?", (task_key(request),)).fetchone()
            status = (task["status"] if run_id else task["last_status"]) if task else None
            error = task["error_code"] if task else None
            if row is None:
                return ObservationSelection(plan.configuration_version, plan.candidates[0].source_id,
                                            None, None, None, None, (), ("Нет совместимого проверенного результата",), status, error)
            warnings = json.loads(row["warnings_json"])
            if run_id is None and self.coordinator._now() - datetime.fromisoformat(row["checked_at"]) >= timedelta(hours=24):
                warnings.append("Проверка старше 24 часов; сохранённые даты наблюдений не изменены")
            if status in {"error", "interrupted", "pending", "running"}:
                warnings.append("Используются сохранённые данные; последняя попытка не подтверждает актуальность")
            fallback = row["source_id"] != plan.candidates[0].source_id
            observations = tuple(json.loads(row["observations_json"]))
            if run_id is None and request.dataset in {"daily", "fx"}:
                # Combine compatible batches from this one actual source only.
                # The newest receipt wins per date/field; never splice APIs.
                series = {}
                for batch in self._compatible_receipts(plan, source_id=row["source_id"]):
                    contributed = False
                    for item in json.loads(batch["observations_json"]):
                        key = (item["session_date"], item["quote"]["field"]) if request.dataset == "daily" else (item["fx"]["rate_date"],)
                        if key not in series:
                            series[key] = item
                            contributed = True
                    if contributed:
                        warnings.extend(json.loads(batch["warnings_json"]))
                observations = tuple(series[k] for k in sorted(series))
            return ObservationSelection(plan.configuration_version, plan.candidates[0].source_id,
                                        row["source_id"], row["run_id"], row["checked_at"],
                                        "temporary_unavailable" if fallback else None,
                                        observations, tuple(dict.fromkeys(warnings)), status, error)
