"""Opt-in v6 to v7 on a NEW copy, with full row comparison and backup restore."""
import argparse
from contextlib import closing
from datetime import datetime, UTC
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from capital_observatory.catalog import Catalog
from capital_observatory.history import HistorySettings
from capital_observatory.migrations import V1_COLUMNS, V2_COLUMNS, V3_COLUMNS, V4_COLUMNS, V5_COLUMNS, V6_COLUMNS
from tools.check import deny_network
from tools.verify_sync import rows


def main(argv=None):
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args(argv)
    source, directory = args.source.resolve(strict=True), args.directory.resolve()
    before = hashlib.sha256(source.read_bytes()).digest()
    directory.mkdir(parents=True, exist_ok=False)
    copied = directory / "catalog.sqlite3"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        if original.execute("PRAGMA user_version").fetchone()[0] != 6:
            raise RuntimeError("Expected v6; source unchanged")
        with closing(sqlite3.connect(copied)) as target:
            original.backup(target)
    tables = (*V1_COLUMNS, *V2_COLUMNS, *V3_COLUMNS, *V4_COLUMNS, *V5_COLUMNS, *V6_COLUMNS)
    with Catalog(copied) as catalog:
        baseline = rows(catalog.db, tables)
        backup = catalog.migrate(target_version=7)
        actual = rows(catalog.db, tables)
        actual["schema_migration"] = [r for r in actual["schema_migration"] if r[0] < 7]
        if actual != baseline or catalog.migrate(target_version=7) is not None:
            raise RuntimeError("Old rows changed or migration not idempotent")
        if catalog.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or catalog.db.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("Integrity check failed")
        settings = HistorySettings(catalog, clock=lambda: datetime.now(UTC))
        if settings.configuration() != {"base_version": 0, "entries": []} or settings.ranges():
            raise RuntimeError("Migration fabricated calendar/history")
        restored = directory / "restored-v6.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as prior:
            if prior.schema_version != 6 or rows(prior.db, tables) != baseline:
                raise RuntimeError("Restored backup differs")
    if hashlib.sha256(source.read_bytes()).digest() != before:
        raise RuntimeError("Source changed")
    print(json.dumps({"schema_version": 7, "old_rows_preserved": True, "restore_matches": True,
                      "source_unchanged": True, "calendar": 0, "ranges": 0,
                      "instruments": len(baseline["instrument"]), "listings": len(baseline["trading_listing"]),
                      "latest_fields": len(baseline["market_quote_latest"]), "fx_rows": len(baseline["fx_rate"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
