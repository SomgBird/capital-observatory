"""Opt-in MD-02 migration/import on a separate review copy. No network access."""
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from capital_observatory.catalog import Catalog
from capital_observatory.legacy_market import preview_legacy_market, apply_legacy_market
from capital_observatory.market_data import MarketStore
from tools.audit_legacy import deny_network, snapshot


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    original = ROOT / "data/md01-review"
    target = ROOT / "data/md02-review"
    before = snapshot(original)
    legacy_root = ROOT / ".old_project/portfolio-moex"
    legacy_before = snapshot(legacy_root)
    target.mkdir(parents=True, exist_ok=True)
    copied = target / "legacy-source.json"
    if copied.exists() and copied.read_bytes() != (original / "legacy-source.json").read_bytes():
        raise RuntimeError("Review source changed; choose a fresh review directory manually")
    if not copied.exists():
        shutil.copyfile(original / "legacy-source.json", copied)
    path = target / "catalog.sqlite3"
    try:
        if not path.exists():
            with Catalog(original / "catalog.sqlite3") as source:
                with closing(sqlite3.connect(path)) as destination:
                    source.db.backup(destination)
        with Catalog(path) as catalog:
            identity = catalog._version()
            catalog.migrate(target_version=2)
            if catalog._version() != identity:
                raise RuntimeError("Migration changed catalogue identities")
            preview = preview_legacy_market(catalog, copied)
            (target / "market-preview.json").write_text(json.dumps(asdict(preview), ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
            apply_legacy_market(catalog, preview)
            store = MarketStore(catalog)
            version = store.version()
            _, changes = apply_legacy_market(catalog, preview_legacy_market(catalog, copied))
            if changes != 0 or store.version() != version:
                raise RuntimeError("Repeated cache import changed storage")
            backup = catalog.backup()
            with tempfile.TemporaryDirectory(prefix="md02-restore-") as temporary:
                restored = Path(temporary) / "restored.sqlite3"
                shutil.copyfile(backup, restored)
                with Catalog(restored) as restored_catalog:
                    if MarketStore(restored_catalog).version() != version:
                        raise RuntimeError("Restored market storage differs")
            print(json.dumps({"schema_version": catalog.schema_version,
                              "instruments": len(catalog.instruments()),
                              "listings": len(catalog.listings()),
                              "quote_fields": len(store.latest()),
                              "quoted_listings": len({r.quote.listing_id for r in store.latest()}),
                              "missing_values": sum(r.quote.value is None for r in store.latest()),
                              "daily_values": len(store.daily()), "fx_rates": len(store.fx_rates()),
                              "repeat_noop": True, "restore_matches": True,
                              "review_directory": str(target)}, ensure_ascii=False))
    finally:
        if snapshot(original) != before or snapshot(legacy_root) != legacy_before:
            raise RuntimeError("MD-01/legacy reference changed")
        print("MD-01 review and legacy source unchanged; network disabled")


if __name__ == "__main__":
    main()
