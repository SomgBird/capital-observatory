"""MD-05.2 application entry point. Explicit scope, access gate and one queue.

MOEX latest and bounded daily history are installed in production;
unimplemented datasets fail visibly, never disappear from mandatory coverage.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime, UTC
import json

from capital_observatory.catalog import CatalogError, currency, text_field
from capital_observatory.market_data import MarketDataError, timestamp
from capital_observatory.market_results import DownloadResult, MarketResults
from capital_observatory.moex import HttpTransport, MoexAdapter, MoexError
from capital_observatory.request_queue import (
    ProviderHttpError, ProviderNetworkError, ProviderPolicy, ProviderUnavailable, RequestJob,
)
from capital_observatory.source_routing import RouteRequest, RoutingError, SourceRouter, plan_from_dict
from capital_observatory.sync import RefreshCoordinator, SyncError


class AccessDenied(CatalogError):
    pass


def scope_from_json(payload):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result
    try:
        if len(payload) > 2_000_000:
            raise ValueError("size")
        data = json.loads(payload, object_pairs_hook=unique)
        if (not isinstance(data, dict) or set(data) != {"base_version", "requests"}
                or type(data["base_version"]) is not int or not isinstance(data["requests"], list)):
            raise ValueError("structure")
        return data["base_version"], tuple(RouteRequest(**r) for r in data["requests"])
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise SyncError("Неверный JSON охвата: нужны base_version и requests") from exc


@dataclass(frozen=True)
class ScopePreview:
    base_version: int
    requests: tuple[RouteRequest, ...]
    warnings: tuple[str, ...]
    database_version: tuple[int, str]


class RefreshSettings:
    def __init__(self, catalog, registry=None, *, clock=None):
        if catalog.schema_version < 6:
            raise SyncError("Нужна явная миграция до v6 с backup")
        self.catalog, self.db = catalog, catalog.db
        self.clock = clock or (lambda: datetime.now(UTC))
        self.router = SourceRouter(catalog, registry, clock=self.clock)

    def scope(self):
        row = self.db.execute("SELECT * FROM refresh_scope_revision ORDER BY version DESC LIMIT 1").fetchone()
        return (row["version"], tuple(RouteRequest(**r) for r in json.loads(row["requests_json"]))) if row else (0, ())

    def preview_scope(self, requests, *, base_version):
        requests = tuple(requests)
        if type(base_version) is not int or base_version != self.scope()[0]:
            raise SyncError("Охват изменился; повторите preview")
        if len(requests) > 10000:
            raise SyncError("Слишком большой охват")
        unique, warnings = {}, []
        with self.catalog.transaction(write=False):
            for request in requests:
                if not isinstance(request, RouteRequest):
                    raise SyncError("Ожидался RouteRequest")
                self.router._context(request.scope, request.target, request.dataset)
                for field in ("unit", "semantics"):
                    text_field(getattr(request, field), field, pattern=r"[A-Za-z0-9_.:-]{1,100}")
                if not isinstance(request.currency, str) or request.currency != "" and currency(request.currency) != request.currency:
                    raise SyncError("Нужна каноническая валюта")
                identity = (request.scope, request.target, request.dataset)
                if identity in unique and unique[identity] != request:
                    raise SyncError("Противоречивые параметры одного набора")
                unique[identity] = request
                try:
                    self.router._resolve(request, self.router._configuration())
                except RoutingError as exc:
                    warnings.append(f"{request.target}/{request.dataset}: {exc.code}")
            return ScopePreview(base_version, tuple(unique[k] for k in sorted(unique)),
                                tuple(sorted(set(warnings))), self.catalog._database_version())

    def apply_scope(self, preview):
        backup = self.catalog.backup()
        with self.catalog.transaction():
            if preview.database_version != self.catalog._database_version() or preview.base_version != self.scope()[0]:
                raise SyncError("БД изменилась; повторите preview охвата")
            version = preview.base_version + 1
            self.db.execute("INSERT INTO refresh_scope_revision VALUES (?,?,?)",
                            (version, timestamp(self.clock(), optional=False),
                             json.dumps([asdict(r) for r in preview.requests], sort_keys=True)))
        return version, backup

    def access_history(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM source_access_revision ORDER BY id")]

    def record_access(self, source_id, dataset, *, enabled, evidence, confirmed_by, expires_at=None):
        """Explicit operator attestation of automated retrieval AND local storage.

        HTTP availability is not evidence. This method never infers permission;
        revocation appends a new decision and never clears a provider's 403.
        """
        source, contract = self.router._source(source_id)
        if dataset not in {c.dataset for c in contract.capabilities} or type(enabled) is not bool:
            raise SyncError("Неподдерживаемый набор/решение доступа")
        if source["access_status"] == "disabled" and enabled:
            raise SyncError("Источник отключён")
        for value, field in ((evidence, "evidence"), (confirmed_by, "confirmed_by")):
            text_field(value, field)
        now = timestamp(self.clock(), optional=False)
        expires = timestamp(expires_at)
        if expires and expires <= now:
            raise SyncError("Подтверждение уже истекло")
        with self.catalog.transaction():
            cursor = self.db.execute("INSERT INTO source_access_revision "
                                    "(source_id,dataset,adapter_version,enabled,evidence,confirmed_by,recorded_at,expires_at) "
                                    "VALUES (?,?,?,?,?,?,?,?)",
                                    (source_id, dataset, contract.version, int(enabled), evidence, confirmed_by, now, expires))
            return cursor.lastrowid

    def check_access(self, candidate):
        source = self.db.execute("SELECT * FROM data_source WHERE id=?", (candidate.source_id,)).fetchone()
        row = self.db.execute("SELECT * FROM source_access_revision WHERE source_id=? AND dataset=? "
                              "ORDER BY id DESC LIMIT 1", (candidate.source_id, candidate.mapping.dataset)).fetchone()
        now = timestamp(self.clock(), optional=False)
        if (not source or source["kind"] != "provider" or source["access_status"] != "unverified"
                or source["code"] != candidate.adapter_code or not row or not row["enabled"]
                or row["adapter_version"] != candidate.adapter_version or row["recorded_at"] > now
                or row["expires_at"] and row["expires_at"] <= now):
            raise AccessDenied("access_unconfirmed")


@dataclass(frozen=True)
class WorkItem:
    key: str
    plan: object
    failures: tuple[str, ...] = ()
    history: dict | None = None

    @property
    def candidate(self):
        return self.plan.select(self.failures)


@dataclass(frozen=True)
class DownloadJob:
    """An adapter supplies bounded jobs, each returning one DTO per work item.

    Operations perform one request/parse, never call queue.run themselves.
    All retries and provider state belong to the executor's durable queue.
    """
    items: tuple[WorkItem, ...]
    request: RequestJob


class MoexLatestDownloader:
    code = "moex"
    version = "md04-v1"
    datasets = frozenset({"latest", "daily"})
    policy = ProviderPolicy()

    def __init__(self, transport=None):
        self.transport = transport if transport is not None else HttpTransport()

    def jobs(self, items, catalog, clock):
        if items[0].plan.request.dataset == "daily":
            from capital_observatory.history import HistoryDownload
            for item in items:
                yield HistoryDownload(item, catalog, self.transport, clock, self.version).job()
            return
        listings = {i.id: i for i in catalog.listings()}
        targets = []
        by_id = {}
        for item in items:
            mapping = item.candidate.mapping
            listing = listings[mapping.target]
            # External identifiers are always from the frozen mapping.
            listing = replace(listing, symbol=mapping.external_id, venue=mapping.venue, board=mapping.board)
            targets.append((listing, mapping.market))
            by_id[listing.id] = item
        adapter = MoexAdapter(self.transport, clock=clock)
        # Same batching implementation as MD-04, no second queue is drained.
        from capital_observatory.moex import snapshot_batches
        for batch, job in zip(snapshot_batches(targets), adapter.snapshot_jobs(targets), strict=True):
            batch_items = tuple(by_id[listing.id] for listing in batch.listings)
            def load(timeout, job=job, batch_items=batch_items):
                snapshots = job.operation(timeout)
                snapshots = {s.listing_id: s for s in snapshots}
                return tuple(DownloadResult(mapping=item.candidate.mapping,
                    adapter_version=self.version, checked_at=clock(),
                    latest=snapshots[item.plan.request.target].latest, failures=item.failures)
                    for item in batch_items)
            yield DownloadJob(batch_items, RequestJob(self.code, job.key, load))


@dataclass(frozen=True)
class RefreshOutcome:
    disposition: str
    run_id: str | None = None
    status: str | None = None
    due_at: str | None = None


class RefreshExecutor:
    def __init__(self, catalog, registry=None, *, clock=None, downloaders=None, queue_options=None):
        self.coordinator = RefreshCoordinator(catalog, registry, clock=clock)
        self.settings = RefreshSettings(catalog, registry, clock=self.coordinator.clock)
        self.results = MarketResults(catalog, coordinator=self.coordinator)
        installed = (MoexLatestDownloader(),) if downloaders is None else tuple(downloaders)
        self.downloaders = {d.code: d for d in installed}
        if len(self.downloaders) != len(installed):
            raise SyncError("Повтор исполнителя API")
        self.queue_options = queue_options or {}
        self._startup_checked = False

    def startup(self):
        """One decision per application session; no timers or catch-up cycles."""
        if self._startup_checked:
            return RefreshOutcome("startup_already_checked")
        self._startup_checked = True
        return self.refresh(trigger="automatic")

    def refresh(self, *, trigger="manual"):
        if trigger not in {"manual", "automatic"}:
            raise SyncError("Backfill требует отдельного диапазона MD-07")
        _, requests = self.settings.scope()
        return self._execute(requests, trigger=trigger)

    def backfill(self, request, from_date, till_date, *, recheck=False):
        if request.dataset != "daily" or request.scope != "listing":
            raise SyncError("Backfill поддерживает только дневную историю листинга")
        from capital_observatory.history import HistorySettings
        history = HistorySettings(self.coordinator.catalog, clock=self.coordinator.clock)
        # Validate the explicit range before reserving a run or attempting I/O.
        plan = self.coordinator.router.resolve(request)
        history.prepare(plan, self.coordinator.clock(), bounds=(from_date, till_date), recheck=recheck)
        return self._execute((request,), trigger="backfill", bounds=(from_date, till_date), recheck=recheck)

    def _execute(self, requests, *, trigger, bounds=None, recheck=False):
        if not requests:
            return RefreshOutcome("scope_empty")
        c = self.coordinator
        def prepare(plan, now):
            if plan.request.dataset != "daily" or plan.candidates[0].adapter_code != "moex":
                return {}
            from capital_observatory.history import HistorySettings
            return {"history": HistorySettings(c.catalog, clock=c.clock).prepare(
                plan, now, bounds=bounds, recheck=recheck)}
        start = c.acquire(requests, trigger=trigger, prepare=prepare)
        if start.disposition != "started":
            return RefreshOutcome(start.disposition, start.run_id, due_at=start.due_at)
        with c.worker(start.token):
            tasks = [t for _, group in c.groups(start.token) for t in group]
            pending = [WorkItem(t["task_key"], plan_from_dict(t["plan"]), history=t["plan"].get("history")) for t in tasks]
            policies = {candidate.adapter_code: self.downloaders[candidate.adapter_code].policy
                        for item in pending for candidate in item.plan.candidates
                        if candidate.adapter_code in self.downloaders}
            queue = c.request_queue(start.token, policies, **self.queue_options) if policies else None
            continuations = []
            while pending or continuations:
                groups, jobs, retry = {}, continuations, []
                continuations = []
                for item in pending:
                    candidate = item.candidate
                    downloader = self.downloaders.get(candidate.adapter_code)
                    try:
                        self._guard(item)
                    except AccessDenied:
                        self.results.reject(start.token, item.plan.request, "access_unconfirmed")
                        continue
                    if (downloader is None or downloader.version != candidate.adapter_version
                            or candidate.mapping.dataset not in downloader.datasets):
                        self.results.reject(start.token, item.plan.request, "executor_unsupported")
                        continue
                    m = candidate.mapping
                    groups.setdefault((candidate.adapter_code, candidate.source_id, m.dataset, m.market, m.board), []).append(item)
                for key, items in groups.items():
                    try:
                        batches = tuple(self.downloaders[key[0]].jobs(tuple(items), c.catalog, c.clock))
                    except (MoexError, KeyError, ValueError):
                        for item in items:
                            self.results.reject(start.token, item.plan.request, "schema")
                        continue
                    # A buggy adapter cannot omit tasks, repeat them or substitute another provider.
                    emitted = [i.key for batch in batches for i in batch.items]
                    if (sorted(emitted) != sorted(i.key for i in items)
                            or any(b.request.provider != key[0] for b in batches)):
                        raise SyncError("adapter_job_coverage")
                    jobs.extend(batches)
                guarded = []
                for batch in jobs:
                    def operation(timeout, batch=batch):
                        for item in batch.items:
                            self._guard(item)  # Also checked immediately before every retry.
                        return batch.request.operation(timeout)
                    guarded.append(replace(batch.request, operation=operation))
                responses = queue.run(guarded) if guarded else ()
                by_key = {(r.provider, r.key): r for r in responses}
                for batch in jobs:
                    response = by_key[(batch.request.provider, batch.request.key)]
                    if response.error:
                        code = self._error(response.error, queue.state(batch.request.provider), queue.monotonic())
                        for item in batch.items:
                            failures = item.failures + (code,)
                            if code == "temporary_unavailable":
                                try:
                                    item.plan.select(failures)
                                except RoutingError:
                                    pass
                                else:
                                    retry.append(replace(item, failures=failures))
                                    continue
                            self.results.reject(start.token, item.plan.request, code)
                        continue
                    values = response.value
                    from capital_observatory.history import HistoryContinuation
                    if isinstance(values, HistoryContinuation):
                        next_job = values.job
                        if next_job.items != batch.items or next_job.request.provider != batch.request.provider:
                            raise SyncError("adapter_continuation_coverage")
                        continuations.append(next_job)
                        continue
                    if not isinstance(values, tuple) or len(values) != len(batch.items):
                        for item in batch.items:
                            self.results.reject(start.token, item.plan.request, "schema")
                        continue
                    for item, result in zip(batch.items, values, strict=True):
                        try:
                            self._guard(item)  # Revocation during a request prevents commit.
                            if not isinstance(result, DownloadResult) or result.failures != item.failures:
                                raise MarketDataError("Invalid result provenance")
                            self.results.commit(start.token, item.plan.request, result)
                        except AccessDenied:
                            self.results.reject(start.token, item.plan.request, "access_unconfirmed")
                        except (MarketDataError, RoutingError):
                            self.results.reject(start.token, item.plan.request, "validation")
                pending = retry
                c.heartbeat(start.token)
            status = c.finish(start.token)
        return RefreshOutcome("completed", start.run_id, status)

    def _guard(self, item):
        # Do not let a reserve bypass a revocation of the original source.
        for candidate in item.plan.candidates[:len(item.failures) + 1]:
            self.settings.check_access(candidate)

    @staticmethod
    def _error(error, state, now):
        if isinstance(error, AccessDenied):
            return "access_unconfirmed"
        if state.blocked or isinstance(error, ProviderHttpError) and error.status == 403:
            return "http_403"
        if state.last_http_status == 429 or isinstance(error, ProviderHttpError) and error.status == 429:
            return "http_429"
        if isinstance(error, (ProviderNetworkError, TimeoutError)) or (
                isinstance(error, ProviderHttpError) and 500 <= error.status <= 599):
            return "temporary_unavailable"
        if isinstance(error, ProviderUnavailable):
            # A durable breaker is technical unavailability; an ordinary pacing
            # deadline is not evidence of a failed source and cannot switch it.
            return "temporary_unavailable" if state.circuit_until > now else "provider_paused"
        if isinstance(error, ProviderHttpError):
            return f"http_{error.status}"
        if isinstance(error, MoexError):
            return "schema"
        if isinstance(error, MarketDataError):
            return "validation"
        return "adapter_error"
