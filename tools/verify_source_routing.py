"""Opt-in v2→v3 check on a new copy, with restore and full old-row comparison."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from capital_observatory.catalog import Catalog
from capital_observatory.source_routing import SourceRouter
from capital_observatory.migrations import V1_COLUMNS, V2_COLUMNS
from tools.check import deny_network


def rows(db, tables):
    return {table: sorted((tuple(row) for row in db.execute(f'SELECT * FROM "{table}"')), key=repr)
            for table in tables}


def main(argv=None):
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True, help="New directory; never overwritten")
    args = parser.parse_args(argv)
    source, directory = args.source.resolve(strict=True), args.directory.resolve()
    before = hashlib.sha256(source.read_bytes()).digest()
    directory.mkdir(parents=True, exist_ok=False)
    copied = directory / "catalog.sqlite3"
    tables = tuple(V1_COLUMNS) + tuple(V2_COLUMNS)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        if original.execute("PRAGMA user_version").fetchone()[0] != 2:
            raise RuntimeError("Expected v2 source; source was not changed")
        with closing(sqlite3.connect(copied)) as target:
            original.backup(target)
    with Catalog(copied) as catalog:
        baseline = rows(catalog.db, tables)
        backup = catalog.migrate(target_version=3)
        actual = rows(catalog.db, tables)
        # v3 adds one migration record; every prior row must remain identical.
        actual["schema_migration"] = [row for row in actual["schema_migration"] if row[0] < 3]
        if actual != baseline or catalog.migrate(target_version=3) is not None:
            raise RuntimeError("Migration changed old rows or was not idempotent")
        if catalog.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or catalog.db.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("Integrity check failed")
        if SourceRouter(catalog).configuration().base_version != 0:
            raise RuntimeError("Migration invented source assignments")
        restored = directory / "restored-v2.sqlite3"
        shutil.copyfile(backup, restored)
        with Catalog(restored) as prior:
            if prior.schema_version != 2 or rows(prior.db, tables) != baseline:
                raise RuntimeError("Backup restore differs")
    if hashlib.sha256(source.read_bytes()).digest() != before:
        raise RuntimeError("Source file changed during verification")
    print(json.dumps({"schema_version": 3, "old_rows_preserved": True, "restore_matches": True,
                      "source_unchanged": True, "configuration_version": 0,
                      "instruments": len(baseline["instrument"]), "listings": len(baseline["trading_listing"]),
                      "latest_fields": len(baseline["market_quote_latest"]), "fx_rows": len(baseline["fx_rate"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
