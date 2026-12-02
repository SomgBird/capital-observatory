"""Offline MD-08 diagnostics over existing records; no writes or refresh calls."""
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone, UTC
import json

from capital_observatory.catalog import CatalogError
from capital_observatory.market_data import MarketStore
from capital_observatory.market_results import MarketResults
from capital_observatory.refresh import AccessDenied, RefreshSettings
from capital_observatory.source_routing import RouteRequest, RoutingError, SourceRouter
from capital_observatory.sync import RefreshCoordinator, task_key


class DataStatus:
    def __init__(self, catalog, registry=None, *, clock=None):
        if catalog.schema_version < 6:
            raise CatalogError("Состояние данных требует явной миграции до v6 с backup")
        self.catalog, self.registry = catalog, registry
        self.clock = clock or (lambda: datetime.now(UTC))

    def read(self):
        # Existing services own read transactions. Detect a concurrent commit
        # across them instead of returning a mixture of configuration/run states.
        now = self.clock()
        for _ in range(3):
            before = self._revision()
            result = self._read(now)
            if before == self._revision():
                return result
        raise CatalogError("Данные изменились во время чтения; обновите состояние из БД")

    def _revision(self):
        # data_version detects commits by other connections; total_changes
        # covers this connection without hashing the entire price history.
        return self.catalog.db.execute("PRAGMA data_version").fetchone()[0], self.catalog.db.total_changes

    def _read(self, now):
        catalog, db = self.catalog, self.catalog.db
        router = SourceRouter(catalog, self.registry, clock=lambda: now)
        results = MarketResults(catalog, self.registry, clock=lambda: now)
        settings = RefreshSettings(catalog, self.registry, clock=lambda: now)
        state = RefreshCoordinator(catalog, self.registry, clock=lambda: now).status()
        config = router.configuration()
        scope_version, scope = settings.scope()
        required = {task_key(r) for r in scope}
        requests = {task_key(r): r for r in scope}
        for mapping in config.mappings:
            request = RouteRequest(mapping.scope, mapping.target, mapping.dataset,
                                   mapping.unit, mapping.currency, mapping.semantics)
            requests.setdefault(task_key(request), request)
        # Retain visibility of removed/failed coverage as historical, never
        # silently include it in the current mandatory scope.
        for row in db.execute("SELECT DISTINCT request_json FROM sync_task"):
            request = RouteRequest(**json.loads(row[0]))
            requests.setdefault(task_key(request), request)
        dataset_states = {r["task_key"]: r for r in state.pop("datasets")}
        datasets = []
        for key, request in sorted(requests.items(), key=lambda kv: (kv[1].target, kv[1].dataset, kv[0])):
            previous = dataset_states.get(key, {})
            item = dict(request=asdict(request), in_scope=key in required,
                        last_attempt_at=previous.get("last_attempt_at"),
                        last_success_at=previous.get("last_success_at"),
                        last_status=previous.get("last_status", "never"),
                        error_code=previous.get("error_code"), route_error=None,
                        selected_source_id=None, actual_source_id=None,
                        policy_scope=None, policy_target=None, reserve_source_ids=[],
                        access=[], checked_at=None, fallback_reason=None,
                        observation_dates=[], unknown_dates=0, observation_count=0,
                        freshness="missing", warnings=[])
            try:
                plan = router.resolve(request)
                item.update(selected_source_id=plan.candidates[0].source_id,
                            policy_scope=plan.policy_scope, policy_target=plan.policy_target,
                            reserve_source_ids=[c.source_id for c in plan.candidates[1:]])
                for candidate in plan.candidates:
                    try:
                        settings.check_access(candidate)
                        allowed = True
                    except AccessDenied:
                        allowed = False
                    item["access"].append({"source_id": candidate.source_id, "confirmed": allowed})
                selected = results.read(request)
                item.update(actual_source_id=selected.actual_source_id, checked_at=selected.checked_at,
                            fallback_reason=selected.fallback_reason, warnings=list(selected.warnings))
                dates = set()
                for observation in selected.observations:
                    fact = observation.get("quote", observation.get("fx", observation))
                    if fact.get("value", fact.get("rate")) is None:
                        continue
                    item["observation_count"] += 1
                    value = (fact.get("observed_at") or fact.get("market_date")
                             or observation.get("session_date") or fact.get("rate_date"))
                    if value:
                        dates.add(value)
                    else:
                        item["unknown_dates"] += 1
                    if request.dataset == "latest" and fact.get("field") == "price":
                        if fact.get("observed_at"):
                            old_price = now - datetime.fromisoformat(fact["observed_at"]) >= timedelta(hours=24)
                        else:
                            old_price = bool(fact.get("market_date") and date.fromisoformat(fact["market_date"]) <
                                             now.astimezone(timezone(timedelta(hours=3))).date())
                        if old_price:
                            item["warnings"].append("Старая дата цены; успешная проверка не означает новую котировку")
                item["observation_dates"] = sorted(dates)
                if item["observation_count"]:
                    item["freshness"] = "checked"
                    if not selected.checked_at or now - datetime.fromisoformat(selected.checked_at) >= timedelta(hours=24):
                        item["freshness"] = "stale_check"
                    if item["unknown_dates"] or selected.warnings:
                        item["warnings"].append("Сохранённые данные могут быть неполными; проверьте даты каждого поля")
            except RoutingError as exc:
                item["route_error"] = exc.code
            datasets.append(item)
        sources = MarketStore(catalog).sources()
        queues = {p["provider"]: p for p in state.pop("providers")}
        providers = []
        for source in sources:
            if source.kind != "provider":
                continue
            queue = queues.get(source.code, {})
            deadlines = [queue[k] for k in ("next_allowed_at", "circuit_until") if queue.get(k)]
            pause_until = max(deadlines) if deadlines else None
            providers.append(dict(source_id=source.id, code=source.code, name=source.name,
                access_status=source.access_status, blocked=bool(queue.get("blocked")),
                pause_until=pause_until, paused=bool(pause_until and datetime.fromisoformat(pause_until) > now),
                requests_total=queue.get("requests", 0), last_http_status=queue.get("last_http_status"),
                updated_at=queue.get("updated_at")))
        runs = [dict(r) for r in db.execute(
            "SELECT id,trigger,configuration_version,started_at,finished_at,lease_until,status "
            "FROM sync_run ORDER BY started_at DESC,rowid DESC LIMIT 100")]
        pending = db.execute("SELECT COUNT(*) FROM sync_task WHERE run_id=? AND status='pending'",
                             (state["active_run_id"],)).fetchone()[0]
        return dict(state=state, configuration_version=config.base_version, scope_version=scope_version,
                    scope_count=len(scope), datasets=datasets, providers=providers, runs=runs,
                    pending_tasks=pending, sources=[asdict(s) for s in sources])
