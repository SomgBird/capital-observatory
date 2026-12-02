"""MD-04: synthetic providers, deterministic clocks, no network or real waits."""
from dataclasses import replace
from datetime import datetime, timedelta, UTC
from email.utils import format_datetime
import threading
import unittest

from capital_observatory.request_queue import (
    ProviderHttpError, ProviderNetworkError, ProviderPolicy, ProviderUnavailable,
    RequestJob, RequestQueue, ProviderState, retry_after_seconds,
)


NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


class FakeClock:
    def __init__(self):
        self.seconds = 0
        self.sleeps = []

    def monotonic(self):
        return self.seconds

    def now(self):
        return NOW + timedelta(seconds=self.seconds)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.seconds += seconds


def queue(clock, policies=None, **kwargs):
    return RequestQueue(policies or {"a": ProviderPolicy(jitter=False), "b": ProviderPolicy(jitter=False)},
                        monotonic=clock.monotonic, utc_now=clock.now, sleep=clock.sleep, **kwargs)


class QueueTests(unittest.TestCase):
    def test_persistence_wait_does_not_shorten_dispatch_interval(self):
        clock, calls = FakeClock(), []
        class Store:
            delayed = False

            def load(self, provider, monotonic, utc_now):
                return ProviderState()

            def save(self, provider, state, monotonic, utc_now):
                if not self.delayed:
                    self.delayed = True
                    clock.sleep(2)
        q = queue(clock, state_store=Store())
        q.run([RequestJob("a", str(n), lambda _: calls.append(clock.seconds)) for n in range(2)])
        self.assertEqual(calls, [2, 3])

    def test_rate_limit_dedup_and_fresh_batch_same_key(self):
        clock, calls = FakeClock(), []
        q = queue(clock)
        def action(timeout):
            calls.append((clock.seconds, timeout))
            return "ok"
        results = q.run([RequestJob("a", "x", action), RequestJob("a", "x", action),
                         RequestJob("a", "y", action)])
        self.assertEqual([r.unwrap() for r in results], ["ok", "ok"])
        q.run([RequestJob("a", "x", action)])
        self.assertEqual(calls, [(0, 12), (1, 12), (2, 12)])
        self.assertEqual(q.state("a").requests, 3)

    def test_429_delta_and_http_date_yield_to_independent_provider(self):
        for retry_after in ("10", format_datetime(NOW + timedelta(seconds=10), usegmt=True)):
            clock, calls = FakeClock(), []
            q = queue(clock)
            def a(timeout):
                calls.append(("a", clock.seconds))
                if len([x for x in calls if x[0] == "a"]) == 1:
                    raise ProviderHttpError(429, retry_after)
                return "a"
            def b(timeout):
                calls.append(("b", clock.seconds))
                return "b"
            results = q.run([RequestJob("a", "x", a), RequestJob("a", "y", a), RequestJob("b", "z", b)])
            self.assertTrue(all(r.error is None for r in results))
            self.assertEqual(calls[:2], [("a", 0), ("b", 0)])
            self.assertEqual([t for p, t in calls if p == "a"], [0, 10, 11])

    def test_long_retry_after_survives_exhausted_attempt_and_later_batches(self):
        clock = FakeClock()
        q = queue(clock, {"a": ProviderPolicy(max_attempts=1, jitter=False), "b": ProviderPolicy()})
        calls = []
        def fail(timeout):
            calls.append(clock.seconds)
            raise ProviderHttpError(429, "3600")
        results = q.run([RequestJob("a", "x", fail), RequestJob("a", "y", fail),
                         RequestJob("b", "z", lambda timeout: "ok")])
        self.assertIsInstance(results[0].error, ProviderHttpError)
        self.assertIsInstance(results[1].error, ProviderUnavailable)
        self.assertEqual(results[2].unwrap(), "ok")
        self.assertEqual(q.state("a").next_allowed, 3600)
        self.assertEqual(q.state("a").last_http_status, 429)
        result = q.run([RequestJob("a", "manual", fail)])[0]
        self.assertIsInstance(result.error, ProviderUnavailable)
        self.assertEqual(calls, [0])
        self.assertEqual(clock.sleeps, [])
        clock.seconds = 3600
        q.run([RequestJob("a", "manual", lambda timeout: "allowed")])[0].unwrap()

    def test_403_stops_all_source_jobs_until_explicit_resolution(self):
        clock, calls = FakeClock(), []
        q = queue(clock)
        def denied(timeout):
            calls.append(1)
            raise ProviderHttpError(403)
        results = q.run([RequestJob("a", "x", denied), RequestJob("a", "y", denied),
                         RequestJob("b", "z", lambda timeout: 7)])
        self.assertEqual(calls, [1])
        self.assertEqual(results[0].attempts, 1)
        self.assertIsInstance(results[1].error, ProviderUnavailable)
        self.assertEqual(results[2].unwrap(), 7)
        clock.seconds = 100_000
        self.assertIsInstance(q.run([RequestJob("a", "new", denied)])[0].error, ProviderUnavailable)
        q.clear_access_block("a")
        self.assertEqual(q.run([RequestJob("a", "new", lambda timeout: 8)])[0].unwrap(), 8)

    def test_bounded_backoff_for_network_timeout_and_5xx(self):
        for error in (ProviderNetworkError("offline"), TimeoutError(), ProviderHttpError(503)):
            clock, attempts = FakeClock(), []
            q = queue(clock)
            def fail(timeout):
                attempts.append(clock.seconds)
                raise error
            result = q.run([RequestJob("a", "x", fail)])[0]
            self.assertIs(result.error, error)
            self.assertEqual((result.attempts, attempts), (3, [0, 5, 15]))
            self.assertEqual(q.state("a").next_allowed, 35)

    def test_permanent_http_and_contract_errors_are_not_retried(self):
        for error in (ProviderHttpError(400), ProviderHttpError(404), ValueError("schema")):
            clock, calls = FakeClock(), []
            q = queue(clock)
            def fail(timeout):
                calls.append(1)
                raise error
            result = q.run([RequestJob("a", "x", fail)])[0]
            self.assertEqual(calls, [1])
            with self.assertRaises(type(error)):
                result.unwrap()

    def test_circuit_breaker_survives_calls_and_recovers_after_deadline(self):
        clock = FakeClock()
        q = queue(clock, {"a": ProviderPolicy(failure_threshold=2, circuit_cooldown_seconds=30, jitter=False),
                          "b": ProviderPolicy()})
        def fail(timeout):
            raise ProviderHttpError(500)
        results = q.run([RequestJob("a", "x", fail), RequestJob("a", "y", fail),
                         RequestJob("b", "z", lambda timeout: 1)])
        self.assertEqual(results[0].attempts, 2)
        self.assertIsInstance(results[1].error, ProviderUnavailable)
        self.assertEqual(q.state("a").circuit_until, 35)
        self.assertEqual(results[2].unwrap(), 1)
        clock.seconds = 34
        self.assertIsInstance(q.run([RequestJob("a", "z", fail)])[0].error, ProviderUnavailable)
        clock.seconds = 35
        self.assertEqual(q.run([RequestJob("a", "z", lambda timeout: 2)])[0].unwrap(), 2)

    def test_independent_policies_timeouts_and_jitter_cap(self):
        clock, calls = FakeClock(), []
        q = queue(clock, {"a": ProviderPolicy(interval_seconds=2, timeout_seconds=7,
                                              initial_backoff_seconds=4, max_backoff_seconds=5),
                          "b": ProviderPolicy(interval_seconds=3, timeout_seconds=30)}, jitter=lambda: 1.5)
        def a(timeout):
            calls.append(("a", clock.seconds, timeout))
            if len([c for c in calls if c[0] == "a"]) == 1:
                raise ProviderNetworkError()
        def b(timeout):
            calls.append(("b", clock.seconds, timeout))
        q.run([RequestJob("a", "1", a), RequestJob("b", "1", b), RequestJob("b", "2", b)])
        self.assertEqual(calls, [("a", 0, 7), ("b", 0, 30), ("b", 3, 30), ("a", 5, 7)])

    def test_retry_after_parser(self):
        for value in (None, "garbage", "-1", "1.5", "NaN"):
            self.assertIsNone(retry_after_seconds(value, NOW))
        self.assertEqual(retry_after_seconds("9" * 100, NOW), float("inf"))
        self.assertEqual(retry_after_seconds("0", NOW), 0)
        self.assertEqual(retry_after_seconds(format_datetime(NOW - timedelta(days=1)), NOW), 0)

    def test_invalid_retry_after_uses_backoff_and_success_resets_failures(self):
        clock, calls = FakeClock(), []
        q = queue(clock)
        def action(timeout):
            calls.append(clock.seconds)
            if len(calls) == 1:
                raise ProviderHttpError(429, "invalid")
            return 4
        self.assertEqual(q.run([RequestJob("a", "x", action)])[0].unwrap(), 4)
        self.assertEqual(calls, [0, 5])
        self.assertEqual(q.state("a").failures, 0)
        self.assertIsNone(q.state("a").last_error)

    def test_circuit_cooldown_never_shortens_retry_after(self):
        clock = FakeClock()
        q = queue(clock, {"a": ProviderPolicy(failure_threshold=1, circuit_cooldown_seconds=10)})
        def fail(timeout):
            raise ProviderHttpError(429, "3600")
        q.run([RequestJob("a", "x", fail)])
        clock.seconds = 20
        result = q.run([RequestJob("a", "y", lambda timeout: self.fail("early request"))])[0]
        self.assertIsInstance(result.error, ProviderUnavailable)
        self.assertEqual(q.state("a").next_allowed, 3600)

    def test_invalid_policy_and_unknown_provider_fail_before_callback(self):
        for changes in ({"interval_seconds": 0}, {"timeout_seconds": float("inf")},
                        {"max_attempts": True}, {"failure_threshold": 0}, {"jitter": 1},
                        {"max_backoff_seconds": 1}):
            with self.assertRaises(ValueError):
                replace(ProviderPolicy(), **changes)
        q = queue(FakeClock())
        with self.assertRaises(ValueError):
            q.run([RequestJob("unknown", "x", lambda timeout: self.fail())])

    def test_two_callers_share_one_serial_worker(self):
        q = queue(FakeClock())
        entered, release = threading.Event(), threading.Event()
        calls, errors = [], []
        def first(timeout):
            calls.append("first-start")
            entered.set()
            if not release.wait(2):
                raise AssertionError("test synchronization failed")
            calls.append("first-end")
        def run(job):
            try:
                q.run([job])[0].unwrap()
            except Exception as error:
                errors.append(error)
        a = threading.Thread(target=run, args=(RequestJob("a", "x", first),))
        b = threading.Thread(target=run, args=(RequestJob("b", "x", lambda timeout: calls.append("second")),))
        a.start()
        self.assertTrue(entered.wait(2))
        b.start()
        release.set()
        a.join(2)
        b.join(2)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(calls, ["first-start", "first-end", "second"])

    def test_new_provider_job_wakes_worker_during_another_providers_pause(self):
        q = RequestQueue({"a": ProviderPolicy(interval_seconds=0.01, initial_backoff_seconds=0.5,
                                              max_backoff_seconds=1, jitter=False),
                          "b": ProviderPolicy()})
        failed = threading.Event()
        calls, errors = [], []
        def a(timeout):
            calls.append("a")
            if len([c for c in calls if c == "a"]) == 1:
                failed.set()
                raise ProviderNetworkError()
        def run(job):
            try:
                q.run([job])[0].unwrap()
            except Exception as error:
                errors.append(error)
        first = threading.Thread(target=run, args=(RequestJob("a", "x", a),))
        first.start()
        self.assertTrue(failed.wait(2))
        second = threading.Thread(target=run, args=(RequestJob("b", "x", lambda timeout: calls.append("b")),))
        second.start()
        first.join(3)
        second.join(3)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(calls, ["a", "b", "a"])
