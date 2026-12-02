"""Single-worker request queue with optional durable state hooks. No scheduler.

Use one instance for all providers/tasks in a worker. MD-05 binds persistence
and fencing; standalone adapters stay process-local. Callbacks own timeouts.
"""
from dataclasses import dataclass, replace
from datetime import datetime, UTC
from email.utils import parsedate_to_datetime
import math
import random
import threading
import time
from typing import Callable


class RequestError(Exception):
    pass


class ProviderHttpError(RequestError):
    def __init__(self, status, retry_after=None):
        self.status, self.retry_after = status, retry_after
        super().__init__(f"HTTP {status}")


class ProviderNetworkError(RequestError):
    pass


class ProviderUnavailable(RequestError):
    """Deferred/stopped, never a successful empty response."""


@dataclass(frozen=True)
class ProviderPolicy:
    interval_seconds: float = 1
    timeout_seconds: float = 12
    max_attempts: int = 3
    initial_backoff_seconds: float = 5
    max_backoff_seconds: float = 300
    jitter: bool = True
    failure_threshold: int = 5
    circuit_cooldown_seconds: float = 900

    def __post_init__(self):
        for name in ("interval_seconds", "timeout_seconds", "initial_backoff_seconds",
                     "max_backoff_seconds", "circuit_cooldown_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        for name in ("max_attempts", "failure_threshold"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_backoff_seconds < self.initial_backoff_seconds or type(self.jitter) is not bool:
            raise ValueError("Invalid backoff/jitter policy")


@dataclass(frozen=True)
class RequestJob:
    provider: str
    key: str
    operation: Callable[[float], object]


@dataclass(frozen=True)
class RequestResult:
    provider: str
    key: str
    attempts: int
    value: object = None
    error: Exception | None = None

    def unwrap(self):
        if self.error is not None:
            raise self.error
        return self.value


@dataclass
class ProviderState:
    next_allowed: float = 0
    circuit_until: float = 0
    blocked: bool = False
    failures: int = 0
    requests: int = 0
    last_error: str | None = None
    last_http_status: int | None = None


@dataclass(eq=False)
class _Pending:
    job: RequestJob
    wait_deadline: float
    attempts: int = 0
    retry_at: float = 0
    result: RequestResult | None = None


def retry_after_seconds(value, now):
    """RFC delay-seconds or HTTP date; invalid/missing values use backoff."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        # Never ignore a valid, unusually long provider pause or overflow int().
        return float(value) if len(value) <= 12 else math.inf
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return None
        return max(0, (date - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


class RequestQueue:
    def __init__(self, policies, *, monotonic=time.monotonic, utc_now=lambda: datetime.now(UTC),
                 sleep=time.sleep, jitter=lambda: random.uniform(0.5, 1.5), max_wait_seconds=60,
                 state_store=None):
        if (isinstance(max_wait_seconds, bool) or not isinstance(max_wait_seconds, (int, float))
                or not math.isfinite(max_wait_seconds) or max_wait_seconds < 0):
            raise ValueError("Invalid queue wait budget")
        if not policies or any(not isinstance(p, str) or not p or not isinstance(v, ProviderPolicy)
                               for p, v in policies.items()):
            raise ValueError("Explicit provider policies are required")
        self.policies = dict(policies)
        self._states = {p: ProviderState() for p in policies}
        self.monotonic, self.utc_now, self.sleep, self.jitter = monotonic, utc_now, sleep, jitter
        self.state_store = state_store
        if state_store is not None:
            self._states = {p: state_store.load(p, monotonic(), utc_now()) for p in policies}
        self.max_wait_seconds = max_wait_seconds
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._pending = []
        self._running = False
        self._runner_thread = None

    def state(self, provider):
        with self._lock:
            return replace(self._states[provider])

    def clear_access_block(self, provider):
        """Explicit operator action after resolving access; never called on retry."""
        with self._lock:
            self._states[provider].blocked = False
            self._persist(provider)

    def _persist(self, provider):
        if self.state_store is not None:
            self.state_store.save(provider, replace(self._states[provider]), self.monotonic(), self.utc_now())

    def run(self, jobs):
        """Deduplicate (provider,key) for this batch, preserve result order.

        A paused provider yields to ready jobs. Long pauses return deferred
        results and retain the deadline for later calls, including manual jobs.
        Concurrent callers join the same queue; a newly queued provider wakes
        the worker during another provider's pause. Only one callback is active.
        """
        jobs = tuple(jobs)
        if any(job.provider not in self.policies or not isinstance(job.key, str)
               or not job.key or not callable(job.operation) for job in jobs):
            raise ValueError("Unknown provider or invalid request job")
        with self._condition:
            if self._runner_thread == threading.get_ident():
                raise RequestError("A request callback cannot recursively drain its own queue")
            handles, seen = [], set()
            for job in jobs:
                key = (job.provider, job.key)
                if key in seen:
                    continue
                seen.add(key)
                handle = next((h for h in self._pending
                               if (h.job.provider, h.job.key) == key), None)
                if handle is None:
                    handle = _Pending(job, self.monotonic() + self.max_wait_seconds)
                    self._pending.append(handle)
                handles.append(handle)
            self._condition.notify_all()
        while True:
            with self._condition:
                if all(h.result is not None for h in handles):
                    return tuple(h.result for h in handles)
                if self._running:
                    self._condition.wait()
                    continue
                self._running = True
                self._runner_thread = threading.get_ident()
            try:
                self._drain()
            except Exception as error:
                # Persistence/fencing failures abort the queue, never allow I/O
                # with an unsaved deadline or leave concurrent waiters stranded.
                with self._condition:
                    for handle in self._pending[:]:
                        self._finish(handle, error=error)
                raise
            finally:
                with self._condition:
                    self._running = False
                    self._runner_thread = None
                    self._condition.notify_all()

    def _finish(self, handle, *, value=None, error=None):
        job = handle.job
        handle.result = RequestResult(job.provider, job.key, handle.attempts, value, error)
        self._pending.remove(handle)
        self._condition.notify_all()

    def _drain(self):
        while True:
            sleep_delay = None
            with self._condition:
                now = self.monotonic()
                eligible = []
                for handle in self._pending[:]:
                    job = handle.job
                    state = self._states[job.provider]
                    due = max(state.next_allowed, handle.retry_at)
                    reason = None
                    if state.blocked:
                        reason = "доступ остановлен после HTTP 403; требуется выяснение причины"
                    elif state.circuit_until > now:
                        reason = "circuit breaker: источник временно остановлен"
                    elif due > max(now, handle.wait_deadline):
                        reason = "задание отложено: пауза провайдера превышает бюджет ожидания"
                    if reason:
                        self._finish(handle, error=ProviderUnavailable(reason))
                    else:
                        eligible.append((due, handle))
                if not eligible:
                    return
                due, handle = min(eligible, key=lambda pair: pair[0])
                if due > now:
                    sleep_delay = min(due - now, 60)
                    if self.sleep is time.sleep:
                        self._condition.wait(timeout=sleep_delay)
                        continue
                else:
                    job = handle.job
                    policy, state = self.policies[job.provider], self._states[job.provider]
                    handle.attempts += 1
                    state.requests += 1
                    state.next_allowed = now + policy.interval_seconds
                    self._persist(job.provider)
            if sleep_delay is not None:
                self.sleep(sleep_delay)  # virtual clock in offline tests
                continue
            dispatched_at = self.monotonic()
            try:
                value = job.operation(policy.timeout_seconds)
            except Exception as error:
                with self._condition:
                    state.next_allowed = max(state.next_allowed, dispatched_at + policy.interval_seconds)
                    state.last_error = str(error)
                    state.last_http_status = error.status if isinstance(error, ProviderHttpError) else None
                    temporary = (isinstance(error, (ProviderNetworkError, TimeoutError))
                                 or isinstance(error, ProviderHttpError)
                                 and (error.status == 429 or 500 <= error.status <= 599))
                    if isinstance(error, ProviderHttpError) and error.status == 403:
                        state.blocked = True
                    if temporary:
                        state.failures += 1
                        delay = min(policy.max_backoff_seconds,
                                    policy.initial_backoff_seconds * 2 ** min(handle.attempts - 1, 30))
                        if policy.jitter:
                            delay = min(policy.max_backoff_seconds, delay * self.jitter())
                        if isinstance(error, ProviderHttpError):
                            retry_after = retry_after_seconds(error.retry_after, self.utc_now())
                            if retry_after is not None:
                                delay = max(delay, retry_after)  # never cap provider's pause
                        state.next_allowed = max(state.next_allowed, self.monotonic() + delay)
                        if state.failures >= policy.failure_threshold:
                            state.circuit_until = self.monotonic() + policy.circuit_cooldown_seconds
                            state.next_allowed = max(state.next_allowed, state.circuit_until)
                            state.failures = 0
                        if handle.attempts < policy.max_attempts and state.circuit_until <= self.monotonic():
                            handle.retry_at = state.next_allowed
                            self._persist(job.provider)
                            continue
                    self._persist(job.provider)
                    self._finish(handle, error=error)
            else:
                with self._condition:
                    # Saving the pre-request deadline can wait on SQLite. Keep
                    # spacing measured from actual dispatch, not before that wait.
                    state.next_allowed = max(state.next_allowed, dispatched_at + policy.interval_seconds)
                    state.failures = 0
                    state.last_error = None
                    state.last_http_status = None
                    self._persist(job.provider)
                    self._finish(handle, value=value)
