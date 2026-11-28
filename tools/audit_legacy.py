"""Read-only, offline stage-0 checks. Run from any working directory.

Requires the existing legacy dependency PySide6; installs nothing. No portfolio
amounts, tickers or private file hashes are printed. The original source stays
under .old_project until the migration plan is approved.
"""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest


def deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise RuntimeError("External network is disabled during the legacy audit")


def snapshot(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }


def inspect_data(core, root):
    data = core.load()
    backup = core.load(root / "data/portfolio_data.json.bak")
    workbook = next((root / "data/imports").glob("*.xlsx"))
    imported = core.import_book(workbook)
    _, _, values, _ = core.calculate(data)
    report = {
        "keys": sorted(data),
        "groups": len(data["groups"]),
        "assets": len(data["assets"]),
        "held_assets": sum(asset["lots"] > 0 for asset in data["assets"]),
        "quotes": len(data["quotes"]),
        "dividends": len(data.get("dividends", {})),
        "unpriced_held_assets": sum(
            asset["lots"] > 0 and value is None
            for asset, value in zip(data["assets"], values)
        ),
        "targets_valid": not core.target_errors(data),
        "workbook_positions_match": imported["assets"] == data["assets"],
        "backup_positions_match": backup["assets"] == data["assets"],
        "fx_source_date": data.get("fx", {}).get("date"),
        "fx_checked_date": data.get("fx", {}).get("checked_date"),
        "fx_refresh_required": core.fx_needs_refresh(data),
    }
    try:
        core.rebalance(data, data.get("deposit", 0))
        report["cached_plan"] = "computed offline; no positions changed"
    except ValueError:
        report["cached_plan"] = "blocked by legacy validation; data unchanged"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return data


def check_calculations(core):
    sample = {
        "groups": [{"name": "Акции", "target": 100}],
        "assets": [
            {"ticker": "AAA", "group": "Акции", "lots": 2, "target": 50},
            {"ticker": "BBB", "group": "Акции", "lots": 1, "target": 50},
        ],
        "quotes": {
            "AAA": {"price": 10, "lot": 10, "currency": "SUR"},
            "BBB": {"price": 50, "lot": 1, "currency": "RUB"},
        },
        "deposit": 1000,
    }
    before = deepcopy(sample)
    lots, remaining = core.rebalance(sample, 1000)
    if lots != [4, 11] or remaining != 50 or sample != before:
        raise RuntimeError("Synthetic rebalance baseline changed")
    bond_value = 10 * core.lot_cost(
        {"group": "Облигации"},
        {"price": 93, "face": 1000, "lot": 1, "accrued": 24, "currency": "RUB"},
    )
    if bond_value != 9540:
        raise RuntimeError("Synthetic bond valuation differs from PF-T07")
    print("Synthetic baseline: buys [4, 11], cash 50; PF-T07: 9540; input unchanged")
    # Report this defect without establishing the legacy result as a requirement.
    tiny = deepcopy(sample)
    tiny["assets"][0]["lots"], tiny["assets"][1]["lots"] = 1, 0
    tiny["quotes"]["AAA"].update(price=100, lot=1)
    tiny["quotes"]["BBB"].update(price=1e-9, lot=1)
    tiny_lots, tiny_cash = core.rebalance(tiny, 0)
    print(f"Diagnostic only: zero-budget tiny lot -> {tiny_lots}, cash {tiny_cash}; "
          "negative cash is a defect, not the target behavior")


def smoke_ui(core, data):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from portfolio_moex.ui.app import App, configure_app

    app = QApplication.instance() or QApplication([])
    configure_app(app)
    with tempfile.TemporaryDirectory(prefix="capital-audit-") as directory:
        path = Path(directory) / "portfolio.json"
        core.save(data, path)
        window = App(path)
        window.show()
        for page in range(3):
            window.navigate(page)
            app.processEvents()
        QTimer.singleShot(30, app.quit)
        status = app.exec()
        if status != 0 or window.worker is not None:
            raise RuntimeError("UI startup failed or unexpectedly started a worker")
        window.close()
    print("Qt offscreen: 3 pages, real-data temporary copy, event loop exited 0")
    return app  # Keep the QApplication alive for the existing UI tests.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests", action="store_true", help="Run the existing 30 tests")
    options = parser.parse_args()
    sys.dont_write_bytecode = True
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.addaudithook(deny_network)
    root = Path(__file__).resolve().parents[1] / ".old_project/portfolio-moex"
    if not (root / "portfolio_moex/core.py").is_file():
        parser.error("Legacy reference is missing: .old_project/portfolio-moex")
    sys.path.insert(0, str(root))
    from portfolio_moex import core
    import PySide6

    print(f"Python {sys.version.split()[0]}; PySide6 {PySide6.__version__}")
    before = snapshot(root)
    try:
        data = inspect_data(core, root)
        check_calculations(core)
        qt_app = smoke_ui(core, data)
        if options.tests:
            suite = unittest.defaultTestLoader.discover(str(root / "tests"), top_level_dir=str(root))
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            if result.testsRun == 0 or not result.wasSuccessful():
                return 1
    finally:
        if snapshot(root) != before:
            raise RuntimeError("Legacy files changed during audit; inspect before continuing")
        print("Legacy source/data/logs unchanged (SHA-256 comparison); network disabled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
