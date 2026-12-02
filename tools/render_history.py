"""Synthetic MD-07 screenshots; no real data or network."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from capital_observatory.ui import CatalogWindow
from tests.test_history import HistoryTests
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication([])
    output = ROOT / "artifacts/md07"
    output.mkdir(parents=True, exist_ok=True)
    case = HistoryTests()
    case.setUp()
    try:
        case.configure(final_hour=20)
        outcome = case.executor().refresh()
        window = CatalogWindow(case.catalog, settings=QSettings(str(case.root / "ui.ini"), QSettings.Format.IniFormat))
        window.setWindowTitle("DEMO · synthetic fixture · MD-07")
        window.refresh_completed(outcome)
        window.history_from.setText("2026-11-25")
        window.history_till.setText("2026-12-02")
        try:
            for theme, width in (("Paper", 720), ("Graphite", 1280)):
                window.theme.setCurrentText(theme)
                window.resize(width, 820)
                for panel, name in ((window.history_panel, "History"), (window.daily_table, "Daily")):
                    window.tabs.setCurrentWidget(panel)
                    window.show()
                    app.processEvents()
                    if not window.grab().save(str(output / f"{name}-{theme}-{width}.png")):
                        raise RuntimeError("Screenshot failed")
        finally:
            window.close()
    finally:
        case.doCleanups()
    print("Synthetic screenshots: artifacts/md07")


if __name__ == "__main__":
    main()
