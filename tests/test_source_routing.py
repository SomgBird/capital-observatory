from contextlib import redirect_stdout, redirect_stderr
from dataclasses import asdict, replace
from datetime import datetime, UTC
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from capital_observatory.__main__ import main
from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.market_data import MarketStore, QuoteValue
from capital_observatory.migrations import SCHEMA_V3
from capital_observatory.source_routing import (
    AdapterContract, AdapterRegistry, Capability, RouteRequest, RoutingError,
    SourceConfiguration, SourceMapping, SourcePolicy, SourceRouter,
    configuration_from_json, default_registry,
)
from tests.test_market_data import create_v1


NOW = datetime(2026, 12, 2, 10, tzinfo=UTC)


def registry():
    capabilities = tuple(Capability(d, "listing", ("equity",), ("shares",),
                                   ("currency_per_security",), (s,))
                         for d, s in (("latest", "snapshot"), ("daily", "close"))) + (
        Capability("metadata", "instrument", ("equity",), ("",), ("metadata",), ("reference",)),
        Capability("payments", "instrument", ("equity",), ("",), ("cash_flow",), ("scheduled",)),
        Capability("fx", "fx", ("currency",), ("",), ("quote_per_base",), ("official_rate",)),
    )
    # Synthetic contracts are confined to tests, never installed in production.
    return AdapterRegistry((*default_registry().contracts(), *(
        AdapterContract(code, "test-v1", "mock", "synthetic", capabilities) for code in ("test-a", "test-b"))))


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "test.sqlite3"
        self.catalog = Catalog(self.path, create=True)
        self.addCleanup(self.catalog.close)
        self.market = MarketStore(self.catalog, clock=lambda: NOW)
        self.a, self.b, self.moex = (self.market.add_source(code, code, kind="provider", access_status="unverified")
                                    for code in ("test-a", "test-b", "moex"))
        self.x, self.y = (self.catalog.add_instrument(name, kind="equity") for name in ("X", "Y"))
        self.lx, self.ly = (self.catalog.add_listing(i.id, "MOEX", "TEST", i.name,
                             settlement_currency="RUB") for i in (self.x, self.y))
        self.router = SourceRouter(self.catalog, registry(), clock=lambda: NOW)

    def mapping(self, source=None, listing=None, dataset="latest"):
        source, listing = source or self.a, listing or self.lx
        return SourceMapping(source.id, dataset, "listing", listing.id, listing.symbol,
                             listing.venue, listing.board, "shares", "currency_per_security", "RUB",
                             "snapshot" if dataset == "latest" else "close")

    def policy(self, source=None, scope="kind", target="equity", dataset="latest", **kwargs):
        return SourcePolicy(scope, target, dataset, ((source or self.a).id,), **kwargs)

    def request(self, listing=None, dataset="latest"):
        return RouteRequest("listing", (listing or self.lx).id, dataset, "currency_per_security", "RUB",
                            "snapshot" if dataset == "latest" else "close")

    def save(self, mappings, policies):
        configuration = SourceConfiguration(self.router.configuration().base_version, tuple(mappings), tuple(policies))
        return self.router.apply(self.router.preview(configuration))

    def assert_error(self, code, callback):
        with self.assertRaises(RoutingError) as caught:
            callback()
        self.assertEqual(caught.exception.code, code)

    def test_independent_targets_select_registered_contracts_without_mutating_observations(self):
        self.market.save(self.a.id, latest=(QuoteValue(listing_id=self.lx.id, field="price", value=Decimal("101.123456789"),
                         unit="currency_per_security", currency="RUB", market_date=NOW.date(), retrieved_at=NOW, quality="verified"),))
        before = self.market.latest()
        self.save([self.mapping(), self.mapping(self.b, self.ly)],
                  [self.policy(), self.policy(self.b, "instrument", self.y.id)])
        fingerprint = self.path.read_bytes()
        for _ in range(2):  # Shared targets in multiple consumers, no portfolio state.
            self.assertEqual(self.router.resolve(self.request()).select().source_id, self.a.id)
            self.assertEqual(self.router.resolve(self.request(self.ly)).select().source_id, self.b.id)
        self.assertEqual(self.market.latest(), before)
        self.assertEqual(self.path.read_bytes(), fingerprint)

    def test_precedence_per_dataset_restart_and_historical_version(self):
        mappings = [self.mapping(s, dataset=d) for s in (self.a, self.b) for d in ("latest", "daily")]
        self.save(mappings, [self.policy(), self.policy(self.b, "instrument", self.x.id),
                             self.policy(dataset="daily")])
        plan1 = self.router.resolve(self.request())
        self.assertEqual((plan1.policy_scope, plan1.select().source_id), ("instrument", self.b.id))
        self.save(mappings, [self.policy(), self.policy(self.b, "instrument", self.x.id),
                             self.policy(self.a, "listing", self.lx.id), self.policy(self.b, dataset="daily")])
        with Catalog(self.path) as reopened:
            router = SourceRouter(reopened, registry())
            self.assertEqual(router.resolve(self.request()).select().source_id, self.a.id)
            self.assertEqual(router.resolve(self.request()).policy_scope, "listing")
            self.assertEqual(router.resolve(self.request(dataset="daily")).select().source_id, self.b.id)
            self.assertEqual(router.resolve(self.request(), version=1), plan1)
        self.assertEqual(self.router.configuration(1).base_version, 1)

    def test_disabled_override_does_not_inherit_default(self):
        self.save([self.mapping()], [self.policy(), self.policy(scope="listing", target=self.lx.id, enabled=False)])
        self.assert_error("disabled", lambda: self.router.resolve(self.request()))

    def test_unassigned_and_missing_mapping_never_choose_by_ticker(self):
        self.assert_error("unassigned", lambda: self.router.resolve(self.request()))
        self.save([self.mapping()], [self.policy()])
        self.assert_error("mapping_missing", lambda: self.router.resolve(self.request(self.ly)))
        other = self.catalog.add_listing(self.x.id, "MOEX", "OTHER", "X", settlement_currency="RUB")
        self.assert_error("mapping_missing", lambda: self.router.resolve(self.request(other)))

    def test_ordered_fallback_only_for_explicit_temporary_unavailability(self):
        self.save([self.mapping(), self.mapping(self.b)], [replace(self.policy(), sources=(self.a.id, self.b.id),
                                                               fallback_on="temporary_unavailable")])
        plan = self.router.resolve(self.request())
        self.assertEqual(plan.select().source_id, self.a.id)
        self.assertEqual(plan.select(("temporary_unavailable",)).source_id, self.b.id)
        for reason in ("403", "429", "access_denied", "schema", "mapping", "missing_data", "licence"):
            self.assert_error("fallback_forbidden", lambda: plan.select((reason,)))
        self.assert_error("source_unavailable", lambda: plan.select(("temporary_unavailable",) * 2))
        self.save([self.mapping(), self.mapping(self.b)], [replace(self.policy(), sources=(self.a.id, self.b.id))])
        self.assert_error("fallback_forbidden", lambda: self.router.resolve(self.request()).select(("temporary_unavailable",)))

    def test_disabled_source_blocks_plan_even_with_reserve(self):
        self.save([self.mapping(), self.mapping(self.b)], [replace(self.policy(), sources=(self.a.id, self.b.id),
                                                               fallback_on="temporary_unavailable")])
        with self.catalog.transaction():
            self.catalog.db.execute("UPDATE data_source SET access_status='disabled' WHERE id=?", (self.a.id,))
        self.assert_error("access_disabled", lambda: self.router.resolve(self.request()))

    def test_currency_units_semantics_and_board_fail_closed(self):
        for changes, code in (({"currency": "USD"}, "currency"), ({"board": "OTHER"}, "mapping"),
                              ({"market": "bonds"}, "capability"), ({"unit": "percent_of_face", "currency": ""}, "capability"),
                              ({"semantics": "close"}, "capability")):
            self.assert_error(code, lambda: self.save([replace(self.mapping(), **changes)], [self.policy()]))
        self.save([self.mapping()], [self.policy()])
        for changes in ({"currency": "USD"}, {"unit": "percent_of_face"}, {"semantics": "close"}):
            self.assert_error("incompatible", lambda: self.router.resolve(replace(self.request(), **changes)))

    def test_moex_contract_has_only_implemented_capabilities_and_exact_mapping(self):
        mapping, policy = self.mapping(self.moex), self.policy(self.moex)
        self.save([mapping], [policy])
        candidate = self.router.resolve(self.request()).select()
        self.assertEqual((candidate.adapter_code, candidate.mapping.market), ("moex", "shares"))
        self.assertEqual(candidate.access_status, "unverified")
        self.assert_error("mapping", lambda: self.save([replace(mapping, external_id="WRONG")], [policy]))
        self.assert_error("capability", lambda: self.save([], [replace(policy, dataset="payments")]))
        with self.assertRaises(RoutingError):
            default_registry().get("test-a")

    def test_moex_prepared_target_works_with_existing_adapter_and_mock_transport(self):
        from capital_observatory.moex import MoexAdapter
        from capital_observatory.request_queue import RequestQueue, ProviderPolicy
        from tests.test_moex import payload
        listing = self.catalog.add_listing(self.x.id, "MOEX", "TEST", "TESTSHARE", settlement_currency="RUB")
        self.save([self.mapping(self.moex, listing)], [self.policy(self.moex)])
        selected = self.router.resolve(self.request(listing)).select()
        transport = Mock()
        transport.get.return_value = payload("shares")
        adapter = MoexAdapter(transport, clock=lambda: NOW, queue=RequestQueue({"moex": ProviderPolicy()}))
        before = self.path.read_bytes()
        result = adapter.snapshot(listing, selected.mapping.market)
        self.assertEqual(result.listing_id, selected.mapping.target)
        self.assertTrue(all(q.listing_id == listing.id for q in result.latest))
        self.assertEqual(transport.get.call_count, 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_malformed_mapping_policy_and_unknown_adapter_do_not_write(self):
        before = self.router.configuration()
        malformed = (
            SourceConfiguration(0, (replace(self.mapping(), dataset=[]),), (self.policy(),)),
            SourceConfiguration(0, (replace(self.mapping(), scope=None),), (self.policy(),)),
            SourceConfiguration(0, (self.mapping(),), (replace(self.policy(), sources=([],)),)),
            SourceConfiguration(0, (self.mapping(),), (replace(self.policy(), fallback_on=[]),)),
        )
        for config in malformed:
            with self.assertRaises(CatalogError):
                self.router.preview(config)
        unknown = self.market.add_source("unregistered", "Unregistered", kind="provider", access_status="unverified")
        self.assert_error("adapter_missing", lambda: self.save([self.mapping(unknown)], [self.policy(unknown)]))
        self.assertEqual(self.router.configuration(), before)

    def test_fx_pair_metadata_payments_independent_datasets(self):
        mappings = [SourceMapping(self.a.id, "fx", "fx", "USD/RUB", "USD-RUB", unit="quote_per_base",
                                   currency="RUB", semantics="official_rate"),
                    SourceMapping(self.a.id, "metadata", "instrument", self.x.id, "company-x", unit="metadata", semantics="reference"),
                    SourceMapping(self.b.id, "payments", "instrument", self.x.id, "security-x", unit="cash_flow", currency="RUB", semantics="scheduled")]
        policies = [self.policy(scope="fx", target="USD/RUB", dataset="fx"),
                    self.policy(dataset="metadata"), self.policy(self.b, dataset="payments")]
        self.save(mappings, policies)
        for mapping in mappings:
            plan = self.router.resolve(RouteRequest(mapping.scope, mapping.target, mapping.dataset,
                                                   mapping.unit, mapping.currency, mapping.semantics))
            self.assertEqual(plan.select().source_id, mapping.source_id)
        self.assert_error("target", lambda: self.save([], [self.policy(scope="fx", target="RUB/RUB", dataset="fx")]))

    def test_duplicate_mapping_and_external_identity_rejected_atomically(self):
        for mappings in ([self.mapping(), self.mapping()],
                         [self.mapping(), replace(self.mapping(listing=self.ly), external_id=self.lx.symbol)]):
            self.assert_error("mapping_duplicate", lambda: self.save(mappings, [self.policy()]))
        self.assertEqual(self.router.configuration().base_version, 0)
        self.assert_error("policy_duplicate", lambda: self.save([self.mapping()], [self.policy(), self.policy()]))

    def test_stale_preview_second_writer_and_failed_insert_preserve_history(self):
        config = SourceConfiguration(0, (self.mapping(),), (self.policy(),))
        preview = self.router.preview(config)
        self.save([self.mapping()], [self.policy()])
        self.assert_error("stale_configuration", lambda: self.router.apply(preview))
        self.assert_error("stale_configuration", lambda: self.router.preview(config))
        before = self.router.configuration()
        preview = self.router.preview(before)
        # Inject a late database failure after revision insertion.
        with self.catalog.transaction():
            self.catalog.db.execute("CREATE TRIGGER fail_policy BEFORE INSERT ON source_policy BEGIN SELECT RAISE(ABORT,'test failure'); END")
        preview = self.router.preview(before)
        with self.assertRaises(sqlite3.IntegrityError):
            self.router.apply(preview)
        self.assertEqual(self.router.configuration(), before)
        self.assertEqual(self.catalog.db.execute("SELECT count(*) FROM source_config_revision").fetchone()[0], 1)

    def test_preview_does_not_write_and_backup_restores_configuration(self):
        before = self.path.read_bytes()
        preview = self.router.preview(SourceConfiguration(0, (self.mapping(),), (self.policy(),)))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(preview.warnings)
        version, backup = self.router.apply(preview)
        self.assertEqual(version, 1)
        restored = self.root / "restored.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as prior:
            self.assertEqual(SourceRouter(prior, registry()).configuration().base_version, 0)
            self.assertEqual(prior.instruments(), self.catalog.instruments())

    def test_strict_json_rejects_unknown_credentials_duplicates_and_bad_version(self):
        config = SourceConfiguration(0, (self.mapping(),), (self.policy(),))
        encoded = json.dumps(asdict(config))
        self.assertEqual(configuration_from_json(encoded), config)
        for payload in ('{"base_version":0,"base_version":1,"mappings":[],"policies":[]}',
                        encoded[:-1] + ',"token":"secret"}', '{"base_version":0}', "[]", b"\xff", "x" * 2_000_001):
            self.assert_error("configuration", lambda: configuration_from_json(payload))
        for value in (True, -1, 1.1):
            with self.assertRaises(RoutingError):
                self.router.preview(replace(config, base_version=value))

    def test_cli_preview_apply_resolve_and_invalid_input_are_offline(self):
        config = SourceConfiguration(0, (self.mapping(self.moex),), (self.policy(self.moex),))
        path = self.root / "config.json"
        path.write_text(json.dumps(asdict(config)), encoding="utf-8")
        before = self.path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "sources-preview", str(path)]), 0)
        self.assertIn("warnings", json.loads(output.getvalue()))
        self.assertEqual(self.path.read_bytes(), before)

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "sources-apply", str(path), "--apply"]), 0)
        self.assertEqual(json.loads(output.getvalue())["saved_version"], 1)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(self.path), "source-resolve", "--scope", "listing", "--target", self.lx.id,
                                  "--dataset", "latest", "--unit", "currency_per_security", "--currency", "RUB", "--semantics", "snapshot"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"][0]["adapter_code"], "moex")
        path.write_text("{}", encoding="utf-8")
        before = self.path.read_bytes()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--db", str(self.path), "sources-apply", str(path), "--apply"]), 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_cli_registration_read_and_duplicate_preserve_existing_source(self):
        path = self.root / "empty.sqlite3"
        with Catalog(path, create=True):
            pass
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(path), "source-add", "moex", "MOEX", "--apply"]), 0)
        result = json.loads(output.getvalue())
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertEqual(result["source"]["access_status"], "unverified")
        before = path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--db", str(path), "sources"]), 0)
        self.assertEqual(json.loads(output.getvalue())["configuration"]["base_version"], 0)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--db", str(path), "source-add", "moex", "Duplicate", "--apply"]), 1)
            self.assertEqual(main(["--db", str(path), "source-add", "unknown", "Unknown", "--apply"]), 1)
        self.assertEqual(path.read_bytes(), before)


class RoutingMigrationTests(unittest.TestCase):
    def test_v2_copy_upgrade_preserves_all_tables_and_backup_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.sqlite3"
            create_v1(path)
            with Catalog(path) as old:
                old.migrate(target_version=2)
                item = old.add_instrument("Existing")
                listing = old.add_listing(item.id, "MOEX", "TEST", "TEST")
                market = MarketStore(old, clock=lambda: NOW)
                source = market.add_source("manual", "manual")
                market.save(source.id, latest=(QuoteValue(listing_id=listing.id, field="price", value=Decimal("123.000000001"),
                            unit="currency_per_security", currency="RUB", market_date=NOW.date(), retrieved_at=NOW, quality="verified"),))
                original = old._database_version()
                copy = old.backup()
                with self.assertRaises(RoutingError):
                    SourceRouter(old)
            with Catalog(copy) as migrated:
                backup = migrated.migrate(target_version=3)
                self.assertEqual(migrated.schema_version, 3)
                self.assertIsNone(migrated.migrate(target_version=3))
                market_values = MarketStore(migrated).latest()
                with Catalog(backup) as restored:
                    self.assertEqual(restored._database_version(), original)
                    self.assertEqual(MarketStore(restored).latest(), market_values)
                    self.assertEqual(restored.instruments(), migrated.instruments())
                self.assertEqual(migrated.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with Catalog(path) as untouched:
                self.assertEqual(untouched._database_version(), original)

    def test_failed_v3_ddl_rolls_back_and_concurrent_market_write_rejects_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v2.sqlite3"
            create_v1(path)
            with Catalog(path) as catalog:
                catalog.migrate(target_version=2)
                before = catalog._database_version()
                with patch("capital_observatory.catalog.SCHEMA_V3", SCHEMA_V3[:1] + ("INVALID SQL",)):
                    with self.assertRaises(sqlite3.Error):
                        catalog.migrate(target_version=3)
                self.assertEqual(catalog._database_version(), before)
                original_backup = catalog.backup
                def concurrent_write():
                    backup = original_backup()
                    with Catalog(path) as other:
                        MarketStore(other).add_source("new", "Other writer")
                    return backup
                with patch.object(catalog, "backup", side_effect=concurrent_write):
                    with self.assertRaisesRegex(CatalogError, "после резервной копии"):
                        catalog.migrate(target_version=3)
                self.assertEqual(catalog.schema_version, 2)
                catalog.migrate(target_version=3)
                self.assertEqual(catalog.schema_version, 3)

    def test_v1_to_v3_in_one_explicit_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v1.sqlite3"
            create_v1(path)
            with Catalog(path) as catalog:
                backup = catalog.migrate(target_version=3)
                self.assertEqual(catalog.schema_version, 3)
                self.assertEqual([r[0] for r in catalog.db.execute("SELECT version FROM schema_migration ORDER BY version")], [2, 3])
                with Catalog(backup) as prior:
                    self.assertEqual(prior.schema_version, 1)


if __name__ == "__main__":
    unittest.main()
