from contextlib import redirect_stdout, redirect_stderr
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.market_data import QuoteValue
from capital_observatory.migrations import SCHEMA_V4, V1_COLUMNS, V2_COLUMNS, V3_COLUMNS
from capital_observatory.request_queue import RequestJob, ProviderPolicy, ProviderHttpError, ProviderUnavailable
from capital_observatory.source_routing import SourceRouter
from capital_observatory.sync import RefreshCoordinator, SyncError, task_key
from tests.test_market_data import create_v1
from tests import test_source_routing as routing
from tests.test_source_routing import registry, NOW


class Clock:
    def __init__(self):
        self.now, self.elapsed = NOW, 0

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds


class SyncTests(unittest.TestCase):
    # Share only fixture helpers, never inherit/rerun the routing test suite.
    mapping = routing.RoutingTests.mapping
    policy = routing.RoutingTests.policy
    request = routing.RoutingTests.request
    save = routing.RoutingTests.save

    def setUp(self):
        routing.RoutingTests.setUp(self)
        self.clock = Clock()
        self.coordinator = RefreshCoordinator(self.catalog, registry(), clock=lambda: self.clock.now)
        self.save([self.mapping(), self.mapping(self.b, self.ly)],
                  [self.policy(), self.policy(self.b, "listing", self.ly.id)])

    def start(self, trigger="automatic", both=False):
        return self.coordinator.acquire([self.request(), *([self.request(self.ly)] if both else [])], trigger=trigger)

    def record(self, start, listing=None, status="unchanged", **kwargs):
        self.coordinator.record(start.token, task_key(self.request(listing)), status=status,
                                source_id=(self.b if listing else self.a).id, **kwargs)

    def complete(self, start, status="unchanged"):
        self.record(start, status=status, **({"error_code": "timeout"} if status == "error" else {}))
        return self.coordinator.finish(start.token)

    def queue(self, start, **kwargs):
        return self.coordinator.request_queue(start.token,
            {"test-a": ProviderPolicy(max_attempts=1, jitter=False),
             "test-b": ProviderPolicy(max_attempts=1, jitter=False)},
            monotonic=lambda: self.clock.elapsed, sleep=self.clock.advance, max_wait_seconds=0, **kwargs)

    def test_exact_24_hours_uses_completion_and_manual_resets_due(self):
        first = self.start()
        self.clock.advance(20)
        self.assertEqual(self.complete(first), "success")
        self.clock.advance(24 * 3600 - 1)
        self.assertEqual(self.start().disposition, "not_due")
        self.clock.advance(1)
        second = self.start()
        self.assertEqual(second.disposition, "started")
        self.complete(second)
        self.clock.advance(3600)
        manual = self.start("manual")
        self.assertEqual(manual.disposition, "started")
        self.clock.advance(10)
        self.complete(manual)
        self.assertEqual(self.coordinator.status()["next_auto_due_at"],
                         (self.clock.now + timedelta(hours=24)).isoformat(timespec="microseconds"))

    def test_failure_restart_no_retry_storm_and_success_not_overwritten(self):
        self.complete(self.start())
        success = self.coordinator.status()["last_success_at"]
        self.clock.advance(3600)
        failed = self.start("manual")
        self.assertEqual(self.complete(failed, "error"), "error")
        for _ in range(10):
            with Catalog(self.path) as other:
                c = RefreshCoordinator(other, registry(), clock=lambda: self.clock.now)
                self.assertEqual(c.acquire([self.request()]).disposition, "not_due")
                self.assertEqual(c.status()["last_success_at"], success)
        self.assertEqual(self.start("manual").disposition, "manual_interval")
        self.clock.advance(60)
        self.assertEqual(self.start("manual").disposition, "started")

    def test_full_coverage_partial_then_missing_mapping_is_error(self):
        first = self.start(both=True)
        self.record(first)
        with self.assertRaises(SyncError):
            self.coordinator.finish(first.token)
        self.record(first, self.ly, "error", error_code="schema")
        self.assertEqual(self.coordinator.finish(first.token), "partial")
        self.assertIsNone(self.coordinator.status()["last_success_at"])
        self.clock.advance(60)
        missing = replace(self.request(), dataset="daily", semantics="close")
        run = self.coordinator.acquire([missing], trigger="manual")
        self.assertEqual(self.coordinator.run(run.run_id)["tasks"][0]["error_code"], "unassigned")
        self.assertEqual(self.coordinator.finish(run.token), "error")

    def test_duplicate_consumers_and_frozen_configuration_and_grouping(self):
        run = self.coordinator.acquire([self.request(), self.request(), self.request(self.ly)])
        original = self.coordinator.groups(run.token)
        self.assertEqual(len(original), 2)
        self.assertEqual(sum(len(tasks) for _, tasks in original), 2)
        self.assertEqual(self.start("manual").run_id, run.run_id)
        self.assertIsNone(self.start("manual").token)
        self.save([self.mapping(self.b), self.mapping(self.b, self.ly)], [self.policy(self.b)])
        self.assertEqual(self.coordinator.groups(run.token), original)
        self.assertEqual(self.coordinator.run(run.run_id)["configuration_version"], 1)

    def test_two_processes_receive_one_run_and_one_owner(self):
        code = '''
import json, sys
from dataclasses import asdict
from capital_observatory.catalog import Catalog
from capital_observatory.source_routing import RouteRequest
from capital_observatory.sync import RefreshCoordinator
from tests.test_source_routing import registry, NOW
from tools.check import deny_network
sys.addaudithook(deny_network)
sys.stdin.readline()
with Catalog(sys.argv[1]) as catalog:
    result=RefreshCoordinator(catalog,registry(),clock=lambda:NOW).acquire([RouteRequest(**json.loads(sys.argv[2]))])
    print(json.dumps(asdict(result)))
'''
        processes = [subprocess.Popen([sys.executable, "-B", "-c", code, str(self.path), json.dumps(asdict(self.request()))],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        try:
            for process in processes:
                process.stdin.write("go\n")
                process.stdin.flush()
            results = []
            for process in processes:
                out, err = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, err)
                results.append(json.loads(out))
            self.assertEqual({r["disposition"] for r in results}, {"started", "existing"})
            self.assertEqual(len({r["run_id"] for r in results}), 1)
            self.assertEqual(sum(r["token"] is not None for r in results), 1)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_expired_lease_recovered_without_success_and_fences_stale_writer(self):
        first = self.start()
        self.clock.advance(120)
        self.assertEqual(self.start().disposition, "not_due")
        self.assertEqual(self.coordinator.run(first.run_id)["status"], "interrupted")
        self.assertIsNone(self.coordinator.status()["last_success_at"])
        second = self.start("manual")
        for action in (lambda: self.coordinator.heartbeat(first.token), lambda: self.complete(first),
                       lambda: self.coordinator.finish(first.token)):
            with self.assertRaises(SyncError):
                action()
        self.assertEqual(self.coordinator.status()["active_run_id"], second.run_id)

    def test_live_worker_lock_prevents_takeover_even_after_lease_expiry(self):
        first = self.start(both=True)
        with self.coordinator.worker(first.token):
            queue = self.queue(first)
            def slow(_):
                self.clock.advance(180)
                with Catalog(self.path) as other:
                    c = RefreshCoordinator(other, registry(), clock=lambda: self.clock.now)
                    self.assertEqual(c.acquire([self.request()], trigger="manual").disposition, "existing")
                    with self.assertRaisesRegex(SyncError, "worker_busy"):
                        with c.worker(first.token):
                            pass
                raise ProviderHttpError(403)
            result = queue.run([RequestJob("test-a", "slow", slow)])[0]
            self.assertIsInstance(result.error, ProviderHttpError)
            self.assertTrue(queue.state("test-a").blocked)
        self.assertTrue(self.coordinator.status()["providers"][0]["blocked"])

    def test_backfill_does_not_change_general_success_or_schedule(self):
        self.complete(self.start())
        before = self.coordinator.status()
        self.clock.advance(60)
        backfill = self.start("backfill")
        self.complete(backfill)
        after = self.coordinator.status()
        for key in ("last_attempt_at", "last_success_at", "last_finished_at", "next_auto_due_at", "last_status"):
            self.assertEqual(after[key], before[key])

    def test_explicit_startup_checks_over_48_hours_and_seven_day_gap_no_catchup(self):
        for hour in range(49):
            run = self.start()
            if hour in (0, 24, 48):
                self.assertEqual(run.disposition, "started")
                self.complete(run)
            else:
                self.assertEqual(run.disposition, "not_due")
            self.clock.advance(3600)
        self.clock.advance(7 * 24 * 3600)
        self.complete(self.start())
        self.assertEqual(self.start().disposition, "not_due")
        self.assertEqual(self.catalog.db.execute("SELECT count(*) FROM sync_run").fetchone()[0], 4)

    def test_unchanged_preserves_market_date_but_advances_success(self):
        first = self.start()
        self.record(first, observed_at=NOW - timedelta(days=3))
        self.coordinator.finish(first.token)
        self.clock.advance(86400)
        self.complete(self.start())
        dataset = self.coordinator.status()["datasets"][0]
        self.assertEqual(dataset["observed_at"], (NOW - timedelta(days=3)).isoformat(timespec="microseconds"))
        self.assertEqual(dataset["last_success_at"], self.clock.now.isoformat(timespec="microseconds"))

    def test_commit_failure_rolls_back_observation_and_dataset_status(self):
        self.market.save(self.a.id, latest=(QuoteValue(
            listing_id=self.lx.id, field="price", value=Decimal("100.25"),
            unit="currency_per_security", currency="RUB", observed_at=NOW,
            retrieved_at=NOW, quality="verified"),))
        run = self.start()
        def broken(db):
            db.execute("UPDATE market_quote_latest SET value='102.75' WHERE source_id=?", (self.a.id,))
            raise RuntimeError("disk failure")
        with self.assertRaises(RuntimeError):
            self.record(run, status="updated", apply=broken)
        self.assertEqual(self.market.latest()[0].quote.value, Decimal("100.25"))
        self.assertEqual(self.coordinator.run(run.run_id)["tasks"][0]["status"], "pending")
        self.assertIsNone(self.coordinator.status()["datasets"][0]["last_success_at"])
        self.record(run, status="updated", apply=lambda db: db.execute(
            "UPDATE market_quote_latest SET value='102.75' WHERE source_id=?", (self.a.id,)))
        self.assertEqual(self.coordinator.finish(run.token), "success")
        self.assertEqual(self.market.latest()[0].quote.value, Decimal("102.75"))

    def test_invalid_results_and_coverage_do_not_claim_success(self):
        with self.assertRaises(SyncError):
            self.coordinator.acquire([])
        with self.assertRaises(SyncError):
            self.coordinator.acquire([self.request(), replace(self.request(), currency="USD")])
        run = self.start()
        for kwargs in ({"status": "updated"}, {"observed_at": NOW + timedelta(days=1)},
                       {"error_code": "oops"}):
            with self.assertRaises(SyncError):
                self.record(run, **kwargs)
        with self.assertRaises(SyncError):
            self.coordinator.record(run.token, task_key(self.request()), status="unchanged", source_id=self.b.id)
        self.complete(run)
        with self.assertRaises(SyncError):
            self.record(run)

    def test_persistent_429_403_and_independent_provider_continue_after_restart(self):
        run = self.start(both=True)
        calls = []
        with self.coordinator.worker(run.token):
            queue = self.queue(run)
            def limited(_):
                calls.append("a")
                raise ProviderHttpError(429, "3600")
            results = queue.run([RequestJob("test-a", "a", limited),
                                 RequestJob("test-b", "b", lambda _: calls.append("b"))])
            self.assertEqual(calls, ["a", "b"])
            self.assertEqual([r.attempts for r in results], [1, 1])
        self.record(run, status="error", error_code="429")
        self.record(run, self.ly)
        self.coordinator.finish(run.token)
        self.clock.advance(60)
        self.assertEqual(self.start("manual").disposition, "provider_paused")
        self.clock.elapsed = 0  # New process monotonic epoch.
        next_run = self.start("manual", both=True)
        with Catalog(self.path) as reopened:
            restarted = RefreshCoordinator(reopened, registry(), clock=lambda: self.clock.now)
            with restarted.worker(next_run.token):
                queue = restarted.request_queue(next_run.token,
                    {"test-a": ProviderPolicy(), "test-b": ProviderPolicy()},
                    monotonic=lambda: self.clock.elapsed, sleep=self.clock.advance, max_wait_seconds=0)
                out = queue.run([RequestJob("test-a", "no", lambda _: self.fail("early request")),
                                 RequestJob("test-b", "yes", lambda _: "B")])
                self.assertEqual(out[0].attempts, 0)
                self.assertEqual(out[1].value, "B")
        self.record(next_run, status="error", error_code="paused")
        self.record(next_run, self.ly)
        self.coordinator.finish(next_run.token)
        self.clock.advance(3540)
        third = self.start("manual", both=True)
        with self.coordinator.worker(third.token):
            queue = self.queue(third)
            def forbidden(_):
                raise ProviderHttpError(403)
            queue.run([RequestJob("test-a", "403", forbidden)])
        self.record(third, status="error", error_code="403")
        self.record(third, self.ly)
        self.coordinator.finish(third.token)
        self.clock.advance(86400)
        fourth = self.start(both=True)
        with self.coordinator.worker(fourth.token):
            queue = self.queue(fourth)
            self.assertTrue(queue.state("test-a").blocked)
            out = queue.run([RequestJob("test-a", "blocked", lambda _: self.fail("403 bypass"))])[0]
            self.assertEqual(out.attempts, 0)
            self.assertIsInstance(out.error, ProviderUnavailable)

    def test_infinite_retry_after_is_durable_not_overflow_or_early_request(self):
        run = self.start(both=True)
        with self.coordinator.worker(run.token):
            queue = self.queue(run)
            def limited(_):
                raise ProviderHttpError(429, "9" * 30)
            queue.run([RequestJob("test-a", "huge", limited)])
        self.record(run, status="error", error_code="429")
        self.record(run, self.ly)
        self.coordinator.finish(run.token)
        self.clock.advance(86400)
        self.assertEqual(self.start().disposition, "provider_paused")
        self.assertEqual(self.coordinator.status()["providers"][0]["next_allowed_at"], "infinity")

    def test_queue_persistence_failure_prevents_network_and_releases_waiters(self):
        run = self.start(both=True)
        with self.coordinator.worker(run.token):
            queue = self.queue(run)
            with patch.object(queue.state_store, "save", side_effect=sqlite3.OperationalError("disk full")):
                with self.assertRaises(sqlite3.OperationalError):
                    queue.run([RequestJob("test-a", "a", lambda _: self.fail("unsaved request"))])
            self.assertEqual(queue._pending, [])

    def test_queue_cannot_run_after_worker_context_and_clock_regression_rejected(self):
        run = self.start(both=True)
        with self.coordinator.worker(run.token):
            queue = self.queue(run)
            with self.assertRaises(SyncError):
                self.queue(run)
        with self.assertRaises(SyncError):
            queue.run([RequestJob("test-a", "late", lambda _: self.fail("worker ended"))])
        self.clock.advance(-1)
        with self.assertRaisesRegex(SyncError, "clock_regressed"):
            self.coordinator.heartbeat(run.token)

    def test_heartbeat_extends_lease_and_breaker_persists_until_exact_deadline(self):
        run = self.start(both=True)
        self.clock.advance(119)
        self.coordinator.heartbeat(run.token)
        self.clock.advance(119)
        self.assertEqual(self.start().disposition, "existing")
        with self.coordinator.worker(run.token):
            queue = self.coordinator.request_queue(run.token,
                {"test-a": ProviderPolicy(max_attempts=1, failure_threshold=1, circuit_cooldown_seconds=900, jitter=False)},
                monotonic=lambda: self.clock.elapsed, sleep=self.clock.advance, max_wait_seconds=0)
            def fail(_):
                raise TimeoutError()
            queue.run([RequestJob("test-a", "fail", fail)])
        self.record(run, status="error", error_code="timeout")
        self.record(run, self.ly)
        self.coordinator.finish(run.token)
        self.clock.advance(899)
        self.assertEqual(self.start("manual").disposition, "provider_paused")
        self.clock.advance(1)
        next_run = self.start("manual", both=True)
        with self.coordinator.worker(next_run.token):
            queue = self.queue(next_run)
            self.assertEqual(queue.run([RequestJob("test-a", "ok", lambda _: "recovered")])[0].value, "recovered")

    def test_error_keeps_previous_dataset_success_observation_and_source(self):
        first = self.start()
        self.record(first, observed_at=NOW - timedelta(days=1))
        self.coordinator.finish(first.token)
        before = self.coordinator.status()["datasets"][0]
        self.clock.advance(86400)
        self.complete(self.start(), "error")
        after = self.coordinator.status()["datasets"][0]
        for key in ("last_success_at", "observed_at", "source_id"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(after["last_status"], "error")

    def test_expired_status_reads_do_not_recover_or_mutate_database(self):
        run = self.start()
        self.clock.advance(121)
        before = self.path.read_bytes()
        self.assertEqual(self.coordinator.status()["active_run_id"], run.run_id)
        self.assertEqual(self.coordinator.run(run.run_id)["status"], "running")
        self.assertEqual(self.path.read_bytes(), before)

    def test_status_cli_read_only_and_never_exposes_owner_token(self):
        run = self.start()
        baseline = self.path.read_bytes()
        for args in ([], ["--run", run.run_id]):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["--db", str(self.path), "sync-status", *args]), 0)
            self.assertNotIn(run.token, output.getvalue())
            self.assertIsInstance(json.loads(output.getvalue()), dict)
        self.assertEqual(self.path.read_bytes(), baseline)

    def test_v3_migration_restore_rollback_and_no_silent_upgrade(self):
        old = self.root / "v3.sqlite3"
        create_v1(old)
        with Catalog(old) as c:
            c.migrate(target_version=3)
            c.add_instrument("Preserved")
        before = old.read_bytes()
        with Catalog(old) as c:
            self.assertEqual(c.schema_version, 3)
            with self.assertRaises(SyncError):
                RefreshCoordinator(c)
        self.assertEqual(before, old.read_bytes())
        with Catalog(old) as c:
            with patch("capital_observatory.catalog.SCHEMA_V4", (*SCHEMA_V4, "INVALID DDL")):
                with self.assertRaises(sqlite3.Error):
                    c.migrate(target_version=4)
            self.assertEqual(c.schema_version, 3)
            tables = tuple(V1_COLUMNS) + tuple(V2_COLUMNS) + tuple(V3_COLUMNS)
            baseline = {t: list(c.db.execute(f'SELECT * FROM "{t}"')) for t in tables}
            backup = c.migrate(target_version=4)
            self.assertIsNone(c.migrate(target_version=4))
            self.assertEqual(c.schema_version, 4)
            for table in tables:
                actual = list(c.db.execute(f'SELECT * FROM "{table}"'))
                if table == "schema_migration":
                    actual = [r for r in actual if r[0] < 4]
                self.assertEqual(actual, baseline[table])
            restored = self.root / "restored.sqlite3"
            shutil.copyfile(backup, restored)
            with Catalog(restored) as r:
                self.assertEqual(r.schema_version, 3)
                for table in tables:
                    self.assertEqual(list(r.db.execute(f'SELECT * FROM "{table}"')), baseline[table])
            self.assertEqual(c.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(c.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v4_backup_race_rejects_and_v1_upgrades_atomically(self):
        old = self.root / "race.sqlite3"
        create_v1(old)
        with Catalog(old) as c:
            c.migrate(target_version=3)
            original = c.backup
            def race():
                backup = original()
                with Catalog(old) as other:
                    other.add_instrument("Other writer")
                return backup
            with patch.object(c, "backup", side_effect=race):
                with self.assertRaises(CatalogError):
                    c.migrate(target_version=4)
            self.assertEqual(c.schema_version, 3)
        v1 = self.root / "v1.sqlite3"
        create_v1(v1)
        with Catalog(v1) as c:
            c.migrate(target_version=4)
            self.assertEqual(c.schema_version, 4)
            self.assertEqual([r[0] for r in c.db.execute("SELECT version FROM schema_migration ORDER BY version")], [2, 3, 4])
