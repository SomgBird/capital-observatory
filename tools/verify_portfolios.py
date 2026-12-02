"""Verify v7 to v8 on a NEW copy, preserving old rows and restoring backup."""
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
from capital_observatory.portfolios import PortfolioDirectory
from tools.check import deny_network
from tools.verify_sync import rows


def main(argv=None):
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args(argv)
    source, directory = args.source.resolve(strict=True), args.directory.resolve()
    before = hashlib.sha256(source.read_bytes()).digest()
    directory.mkdir(parents=True, exist_ok=False)
    target = directory / 'catalog.sqlite3'
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original:
        if original.execute('PRAGMA user_version').fetchone()[0] != 7:
            raise RuntimeError('Expected v7; source unchanged')
        with closing(sqlite3.connect(target)) as copied:
            original.backup(copied)
    with Catalog(target) as catalog:
        tables = tuple(r[0] for r in catalog.db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
        baseline = rows(catalog.db, tables)
        backup = catalog.migrate(target_version=8)
        actual = rows(catalog.db, tables)
        actual['schema_migration'] = [row for row in actual['schema_migration'] if row[0] < 8]
        if actual != baseline or catalog.migrate() is not None:
            raise RuntimeError('Old rows changed or migration not idempotent')
        if catalog.db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or catalog.db.execute('PRAGMA foreign_key_check').fetchall():
            raise RuntimeError('Integrity/FK check failed')
        metadata = PortfolioDirectory(catalog).read()
        if metadata.portfolios or metadata.accounts or metadata.links:
            raise RuntimeError('Migration fabricated portfolios/accounts/links')
        restored = directory / 'restored-v7.sqlite3'
        shutil.copyfile(backup, restored)
        with Catalog(restored) as old:
            if old.schema_version != 7 or rows(old.db, tables) != baseline:
                raise RuntimeError('Restored backup differs')
    if hashlib.sha256(source.read_bytes()).digest() != before:
        raise RuntimeError('Source changed')
    print(json.dumps(dict(schema_version=8, old_rows_preserved=True, restore_matches=True, source_unchanged=True,
                    portfolios=0, accounts=0, links=0, instruments=len(baseline['instrument']),
                    listings=len(baseline['trading_listing']), latest_fields=len(baseline['market_quote_latest']),
                    fx_rows=len(baseline['fx_rate']))))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
