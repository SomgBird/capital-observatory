"""Opt-in MD-01 transfer to a review copy, never to the legacy working storage.

Prints only aggregate counts. The source snapshot, UUID mapping and SQLite
backups stay under the ignored data directory. No provider calls are allowed.
"""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from capital_observatory.catalog import Catalog
from tools.audit_legacy import deny_network, snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / "data/md01-review")
    options = parser.parse_args()
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    legacy = ROOT / ".old_project/portfolio-moex"
    source = legacy / "data/portfolio_data.json"
    before = snapshot(legacy)
    directory = options.directory.resolve()
    if not directory.is_relative_to(ROOT / "data"):
        parser.error("Review directory must be inside this workspace's ignored data directory")
    directory.mkdir(parents=True, exist_ok=True)
    copied_source = directory / "legacy-source.json"
    if copied_source.exists() and copied_source.read_bytes() != source.read_bytes():
        parser.error("Source changed since the previous review; choose a new review directory")
    if not copied_source.exists():
        shutil.copyfile(source, copied_source)
    try:
        with Catalog(directory / "catalog.sqlite3", create=True) as catalog:
            preview = catalog.preview_legacy(copied_source)
            if preview.conflicts:
                raise RuntimeError("Legacy mapping conflicts; application not attempted")
            catalog.apply_legacy(preview)
            version = catalog._version()
            again = catalog.preview_legacy(copied_source)
            catalog.apply_legacy(again)
            if catalog._version() != version:
                raise RuntimeError("Repeated import changed the catalogue")
            if len(catalog.instruments()) != len(preview.rows):
                raise RuntimeError("Legacy instrument count differs from the catalogue")
            backup = catalog.backup()
            with tempfile.TemporaryDirectory(prefix="md01-restore-") as temporary:
                restored = Path(temporary) / "catalog.sqlite3"
                shutil.copyfile(backup, restored)
                with Catalog(restored) as copy:
                    if copy._version() != version:
                        raise RuntimeError("Backup restore differs from the original catalogue")
            report = {"source_sha256": preview.source_sha256, "namespace": preview.namespace,
                      "rows": [asdict(row) for row in preview.rows]}
            (directory / "mapping-report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
            print(json.dumps({"instruments": len(catalog.instruments()),
                              "listings": len(catalog.listings()),
                              "missing_board": sum(row.listing is None for row in preview.rows),
                              "conflicts": len(preview.conflicts),
                              "exact_reimport": True, "backup_restore": True,
                              "private_report_directory": str(directory)}, ensure_ascii=False))
    finally:
        if snapshot(legacy) != before:
            raise RuntimeError("Legacy files changed during verification")
        print("Legacy source/data/logs unchanged; network disabled")


if __name__ == "__main__":
    main()
