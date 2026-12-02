"""Synthetic MD-05.2 UI snapshots; never grant access on a personal database."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from capital_observatory.ui import CatalogWindow
from tests.test_refresh import RefreshTests
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication([])
    output = ROOT / "artifacts/md052"
    output.mkdir(parents=True, exist_ok=True)
    case = RefreshTests()
    case.setUp()
    try:
        case.grant()
        case.executor().refresh()
        case.clock.advance(60)
        case.settings.record_access(case.a.id, "latest", enabled=False, evidence="Synthetic revocation", confirmed_by="test")
        outcome = case.executor().refresh()
        window = CatalogWindow(case.catalog, settings=QSettings(str(case.root / "settings.ini"), QSettings.Format.IniFormat))
        window.setWindowTitle("DEMO · synthetic fixture · MD-05.2")
        window.refresh_completed(outcome)
        window.tabs.setCurrentWidget(window.result_table)
        try:
            for theme, width in (("Paper", 720), ("Graphite", 1280)):
                window.theme.setCurrentText(theme)
                window.resize(width, 820)
                window.show()
                app.processEvents()
                if not window.grab().save(str(output / f"Refresh-{theme}-{width}.png")):
                    raise RuntimeError("Could not save screenshot")
        finally:
            window.close()
    finally:
        case.doCleanups()
    print("Synthetic screenshots saved to artifacts/md052")


if __name__ == "__main__":
    main()
