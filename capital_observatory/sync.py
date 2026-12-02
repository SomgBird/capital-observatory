"""Persistent refresh lifecycle (MD-05). No provider or observation writer is wired here.

An executor must hold worker(), use request_queue(), validate each result, then
record it. Updated observations and their status commit together through apply.
All coverage is mandatory. No empty run can become a successful refresh.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, UTC
import hashlib
import json
import math
import os
from uuid import uuid4

from capital_observatory.catalog import CatalogError
from capital_observatory.market_data import timestamp
from capital_observatory.request_queue import ProviderState, RequestQueue
from capital_observatory.source_routing import RouteRequest, RoutingError, SourceRouter, plan_from_dict


DAY = timedelta(hours=24)


class SyncError(CatalogError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def task_key(request):
    return hashlib.sha256(_json(asdict(request)).encode("utf-8")).hexdigest()


def _date(value):
    return datetime.fromisoformat(value) if value else None


@dataclass(frozen=True)
class StartResult:
    disposition: str
    run_id: str | None = None
    token: str | None = None  # Only the acquiring worker receives the fence.
    due_at: str | None = None


@contextmanager
def _worker_lock(path):
    """OS releases this lock on crash; a live, slow callback cannot be overlapped."""
    with open(str(path) + ".refresh.lock", "a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SyncError("worker_busy") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class RefreshCoordinator:
    def __init__(self, catalog, registry=None, *, clock=None, lease_seconds=120,
                 manual_interval_seconds=60):
        if catalog.schema_version < 4:
            raise SyncError("Нужна явная миграция до v4 с backup")
        for value in (lease_seconds, manual_interval_seconds):
            if type(value) is not int or value <= 0:
                raise SyncError("Интервалы должны быть положительными целыми секундами")
        self.catalog, self.db = catalog, catalog.db
        self.clock = clock or (lambda: datetime.now(UTC))
        self.router = SourceRouter(catalog, registry, clock=self.clock)
        self.lease = timedelta(seconds=lease_seconds)
        self.manual_interval = timedelta(seconds=manual_interval_seconds)
        self._worker_token = None
        self._queue = None

    def _now(self):
        return _date(timestamp(self.clock(), optional=False))

    def status(self):
        """Read-only, including expired leases; reads never recover or start runs."""
        with self.catalog.transaction(write=False):
            state = dict(self.db.execute("SELECT * FROM sync_state WHERE id=1").fetchone())
            state.pop("id")
            state["providers"] = [dict(r) for r in self.db.execute("SELECT * FROM sync_provider_state ORDER BY provider")]
            state["datasets"] = [dict(r) for r in self.db.execute("SELECT * FROM sync_dataset_state ORDER BY task_key")]
            return state

    def run(self, run_id):
        with self.catalog.transaction(write=False):
            row = self.db.execute("SELECT * FROM sync_run WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise SyncError("Запуск не найден")
            result = dict(row)
            result.pop("token")
            result["tasks"] = self._tasks(run_id)
            return result

    def _tasks(self, run_id):
        tasks = []
        for row in self.db.execute("SELECT * FROM sync_task WHERE run_id=? ORDER BY task_key", (run_id,)):
            item = dict(row)
            item["request"] = json.loads(item.pop("request_json"))
            item["plan"] = json.loads(item.pop("plan_json") or "null")
            tasks.append(item)
        return tasks

    def _owned(self, token, now, *, allow_expired=False):
        run = self.db.execute("SELECT r.* FROM sync_run r JOIN sync_state s ON s.active_run_id=r.id "
                              "WHERE r.token=? AND r.status='running'", (token,)).fetchone()
        if run is None or (not allow_expired and _date(run["lease_until"]) <= now):
            raise SyncError("lease_lost: запуск завершён или срок владения истёк")
        if now < _date(run["started_at"]):
            raise SyncError("clock_regressed: часы раньше начала запуска")
        return run

    def _recover(self, now):
        row = self.db.execute("SELECT r.* FROM sync_run r JOIN sync_state s ON s.active_run_id=r.id").fetchone()
        if row is None or _date(row["lease_until"]) > now:
            return row
        # Lease expiry alone cannot prove a live network call has stopped.
        try:
            with _worker_lock(self.catalog.path):
                self.db.execute("UPDATE sync_task SET status='interrupted',error_code='lease_expired',finished_at=? "
                                "WHERE run_id=? AND status='pending'", (timestamp(now), row["id"]))
                self.db.execute("UPDATE sync_dataset_state SET last_status='interrupted',error_code='lease_expired' "
                                "WHERE task_key IN (SELECT task_key FROM sync_task WHERE run_id=? AND status='interrupted')",
                                (row["id"],))
                self._finish(row, now, "interrupted")
        except SyncError as exc:
            if str(exc) != "worker_busy":
                raise
            return row
        return None

    def acquire(self, requests, *, trigger="automatic", prepare=None):
        """Startup/manual share this atomic gate; this performs no I/O to APIs.

        Automatic callers check once on application startup, never on a timer.
        A not-due/paused response must not schedule a later automatic attempt.

        This reserves work, not permission to use a source. An executor must
        separately check access; unverified/local_only do not authorize live I/O.
        """
        if trigger not in {"automatic", "manual", "backfill"}:
            raise SyncError("Неизвестный вид запуска")
        requests = tuple(requests)
        if not requests or any(not isinstance(r, RouteRequest) for r in requests):
            raise SyncError("Нужен явный непустой обязательный охват")
        unique = {}
        for request in requests:
            identity = (request.scope, request.target, request.dataset)
            if identity in unique and request != unique[identity]:
                raise SyncError("Противоречивые единицы/валюта/семантика одной цели")
            unique[identity] = request
        with self.catalog.transaction():
            now = self._now()
            active = self._recover(now)
            if active:
                return StartResult("existing", active["id"])
            state = self.db.execute("SELECT * FROM sync_state WHERE id=1").fetchone()
            if trigger == "automatic" and state["next_auto_due_at"] and now < _date(state["next_auto_due_at"]):
                return StartResult("not_due", due_at=state["next_auto_due_at"])
            recent = max((_date(state[k]) for k in ("last_attempt_at", "last_manual_at") if state[k]), default=None)
            if trigger != "automatic" and recent and now < recent + self.manual_interval:
                return StartResult("manual_interval", due_at=timestamp(recent + self.manual_interval))
            config = self.router._configuration()
            plans = []
            for request in unique.values():
                try:
                    plans.append((request, self.router._resolve(request, config), None))
                except RoutingError as exc:
                    plans.append((request, None, exc.code))
            # If every routable primary is paused, do not manufacture an attempt.
            pauses = []
            for _, plan, error in plans:
                if error:
                    break
                provider = plan.candidates[0].adapter_code
                pause = self.db.execute("SELECT * FROM sync_provider_state WHERE provider=?", (provider,)).fetchone()
                if pause is None:
                    break
                infinite = "infinity" in (pause["next_allowed_at"], pause["circuit_until"])
                due = max((_date(pause[k]) for k in ("next_allowed_at", "circuit_until")
                           if pause[k] and pause[k] != "infinity"), default=now)
                if not pause["blocked"] and not infinite and due <= now:
                    break
                pauses.append(None if pause["blocked"] or infinite else due)
            else:
                due = min((p for p in pauses if p is not None), default=None)
                return StartResult("provider_paused", due_at=timestamp(due))
            run_id, token = str(uuid4()), str(uuid4())
            self.db.execute("INSERT INTO sync_run VALUES (?,?,?,?,?,NULL,?,'running')",
                            (run_id, token, trigger, config.base_version, timestamp(now), timestamp(now + self.lease)))
            if trigger == "backfill":
                self.db.execute("UPDATE sync_state SET active_run_id=?,last_manual_at=? WHERE id=1", (run_id, timestamp(now)))
            else:
                self.db.execute("UPDATE sync_state SET active_run_id=?,last_attempt_at=?,last_status='running',"
                                "next_auto_due_at=?,last_manual_at=CASE WHEN ?='manual' THEN ? ELSE last_manual_at END WHERE id=1",
                                (run_id, timestamp(now), timestamp(now + DAY), trigger, timestamp(now)))
            for request, plan, error in plans:
                saved_plan = asdict(plan) if plan else None
                if saved_plan is not None and prepare is not None:
                    try:
                        saved_plan.update(prepare(plan, now))
                    except CatalogError as exc:
                        error = str(exc) if str(exc).startswith("history_") else "history_configuration"
                key, status = task_key(request), "error" if error else "pending"
                self.db.execute("INSERT INTO sync_task VALUES (?,?,?,?,?,?,NULL,?,NULL)",
                                (run_id, key, _json(asdict(request)), _json(saved_plan) if saved_plan else None,
                                 status, error, timestamp(now) if error else None))
                self.db.execute("INSERT INTO sync_dataset_state VALUES (?,?,NULL,NULL,?,NULL,?) "
                                "ON CONFLICT(task_key) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,"
                                "last_status=excluded.last_status,error_code=excluded.error_code",
                                (key, timestamp(now), status, error))
            return StartResult("started", run_id, token)

    def heartbeat(self, token):
        with self.catalog.transaction():
            now = self._now()
            run = self._owned(token, now)
            self.db.execute("UPDATE sync_run SET lease_until=? WHERE id=?", (timestamp(now + self.lease), run["id"]))

    @contextmanager
    def worker(self, token):
        if self._worker_token is not None:
            raise SyncError("worker_busy")
        with _worker_lock(self.catalog.path):
            self.heartbeat(token)
            self._worker_token = token
            try:
                yield self
            finally:
                self._worker_token = None
                self._queue = None

    def groups(self, token):
        """Frozen primary routes grouped by provider/dataset/market/board, not portfolio.

        Chunking/pagination remain adapter responsibilities. Routing failures stay
        in run.tasks; they are not silently dropped from the required coverage.
        """
        with self.catalog.transaction(write=False):
            run = self._owned(token, self._now())
            groups = {}
            for task in self._tasks(run["id"]):
                if task["status"] != "pending":
                    continue
                source = task["plan"]["candidates"][0]
                mapping = source["mapping"]
                key = (source["adapter_code"], source["source_id"], mapping["dataset"], mapping["market"], mapping["board"])
                groups.setdefault(key, []).append(task)
            return tuple((key, tuple(tasks)) for key, tasks in sorted(groups.items()))

    def record(self, token, key, *, status, source_id=None, observed_at=None, error_code=None, apply=None,
               failures=()):
        """Commit a validated dataset and its status atomically under the lease.

        apply(db) must use this transaction, without network or nested commit.
        MarketResults supplies it; 'updated' without a writer is rejected.
        A writer may return 'unchanged' after a validated idempotent merge.
        'unchanged' means a validated provider check, never an empty/malformed reply.
        """
        if status not in {"updated", "unchanged", "error"}:
            raise SyncError("Недопустимый результат набора")
        if (status == "updated" and not callable(apply)) or (apply is not None and
                (not callable(apply) or status == "error")):
            raise SyncError("updated требует атомарную запись проверенных наблюдений")
        if (status == "error") != bool(error_code):
            raise SyncError("Ошибка требует кода; успех не может содержать ошибку")
        observed = timestamp(observed_at)
        with self.catalog.transaction():
            now = self._now()
            run = self._owned(token, now)
            task = self.db.execute("SELECT * FROM sync_task WHERE run_id=? AND task_key=?", (run["id"], key)).fetchone()
            if task is None or task["status"] != "pending":
                raise SyncError("Набор отсутствует или уже завершён")
            plan = plan_from_dict(json.loads(task["plan_json"]))
            selected = plan.select(failures)
            if source_id is not None and source_id != selected.source_id or status != "error" and source_id is None:
                raise SyncError("Результат должен принадлежать разрешённому зафиксированному источнику")
            if observed_at is not None and _date(observed) > now:
                raise SyncError("Наблюдение из будущего")
            if apply:
                applied_status = apply(self.db)
                if applied_status in ("updated", "unchanged"):
                    status = applied_status
                self._owned(token, self._now())
            finished = timestamp(self._now())
            self.db.execute("UPDATE sync_task SET status=?,error_code=?,source_id=?,finished_at=?,observed_at=? "
                            "WHERE run_id=? AND task_key=?", (status, error_code, source_id, finished, observed, run["id"], key))
            self.db.execute("UPDATE sync_dataset_state SET last_status=?,error_code=?,"
                            "last_success_at=CASE WHEN ?='error' THEN last_success_at ELSE ? END,"
                            "observed_at=CASE WHEN ?='error' THEN observed_at ELSE COALESCE(?,observed_at) END,"
                            "source_id=CASE WHEN ?='error' THEN source_id ELSE ? END WHERE task_key=?",
                            (status, error_code, status, finished, status, observed, status, source_id, key))

    def finish(self, token):
        with self.catalog.transaction():
            now = self._now()
            run = self._owned(token, now)
            statuses = [r[0] for r in self.db.execute("SELECT status FROM sync_task WHERE run_id=?", (run["id"],))]
            if not statuses or "pending" in statuses:
                raise SyncError("Обязательный охват ещё не завершён")
            successes = sum(s in {"updated", "unchanged"} for s in statuses)
            result = "success" if successes == len(statuses) else "partial" if successes else "error"
            self._finish(run, now, result)
            return result

    def _finish(self, run, now, status):
        self.db.execute("UPDATE sync_run SET status=?,finished_at=? WHERE id=?", (status, timestamp(now), run["id"]))
        self.db.execute("UPDATE sync_state SET active_run_id=NULL WHERE id=1")
        if run["trigger"] != "backfill":
            self.db.execute("UPDATE sync_state SET last_finished_at=?,last_status=?,"
                            "last_success_at=CASE WHEN ?='success' THEN ? ELSE last_success_at END,"
                            "next_auto_due_at=CASE WHEN ?='success' THEN ? ELSE next_auto_due_at END WHERE id=1",
                            (timestamp(now), status, status, timestamp(now), status, timestamp(now + DAY)))

    def request_queue(self, token, policies, **kwargs):
        """Bind MD-04 queue to durable UTC pauses and fenced writes for this worker."""
        if self._worker_token != token:
            raise SyncError("Очередь требует удержания worker lock")
        if self._queue is not None:
            raise SyncError("Worker должен использовать одну общую очередь")
        # Reserves belong to the same queue even if absent from primary groups.
        allowed = {candidate["adapter_code"] for _, tasks in self.groups(token)
                   for task in tasks for candidate in task["plan"]["candidates"]}
        if not set(policies).issubset(allowed):
            raise SyncError("Провайдер отсутствует в обязательном охвате")
        self._queue = RequestQueue(policies, utc_now=self.clock, state_store=_QueueStore(self, token), **kwargs)
        return self._queue


class _QueueStore:
    def __init__(self, coordinator, token):
        self.coordinator, self.token = coordinator, token

    def _check(self, now):
        c = self.coordinator
        if c._worker_token != self.token:
            raise SyncError("worker_lock_lost")
        # The OS lock proves no other worker can have taken over even when an
        # individual call outlives the lease; persist its 403/429 before release.
        run = c._owned(self.token, now, allow_expired=True)
        c.db.execute("UPDATE sync_run SET lease_until=? WHERE id=?", (timestamp(now + c.lease), run["id"]))

    def load(self, provider, monotonic, utc_now):
        c = self.coordinator
        with c.catalog.transaction():
            now = c._now()
            self._check(now)
            row = c.db.execute("SELECT * FROM sync_provider_state WHERE provider=?", (provider,)).fetchone()
            if row is None:
                return ProviderState()
            sampled_utc = _date(timestamp(utc_now, optional=False))
            def deadline(value):
                if value == "infinity":
                    return math.inf
                return monotonic + max(0, (_date(value) - sampled_utc).total_seconds()) if value else 0
            return ProviderState(deadline(row["next_allowed_at"]), deadline(row["circuit_until"]),
                                 bool(row["blocked"]), row["failures"], row["requests"], None, row["last_http_status"])

    def save(self, provider, state, monotonic, utc_now):
        c = self.coordinator
        with c.catalog.transaction():
            now = c._now()
            self._check(now)  # Fail closed before another request, including a retry.
            sampled_utc = _date(timestamp(utc_now, optional=False))
            def deadline(value):
                delay = max(0, value - monotonic)
                if not math.isfinite(delay):
                    return "infinity"
                try:
                    return timestamp(sampled_utc + timedelta(seconds=delay))
                except OverflowError:
                    return "infinity"
            c.db.execute("INSERT INTO sync_provider_state VALUES (?,?,?,?,?,?,?,?) "
                         "ON CONFLICT(provider) DO UPDATE SET next_allowed_at=excluded.next_allowed_at,"
                         "circuit_until=excluded.circuit_until,blocked=excluded.blocked,failures=excluded.failures,"
                         "requests=excluded.requests,last_http_status=excluded.last_http_status,updated_at=excluded.updated_at",
                         (provider, deadline(state.next_allowed), deadline(state.circuit_until), int(state.blocked),
                          state.failures, state.requests, state.last_http_status, timestamp(now)))
