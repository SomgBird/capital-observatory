"""Render only synthetic MD-06 test fixtures, with no network or personal data."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from capital_observatory.ui import CatalogWindow
from tests.test_market_results import MarketResultTests
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication([])
    output = ROOT / "artifacts/md06"
    output.mkdir(parents=True, exist_ok=True)
    fixture = MarketResultTests()
    fixture.setUp()
    try:
        fixture.commit(fixture.result(fixture.b, failures=("temporary_unavailable",)))
        run = fixture.start()
        fixture.results.reject(run.token, fixture.request(), "schema")
        fixture.coordinator.finish(run.token)
        settings = QSettings(str(fixture.root / "settings.ini"), QSettings.Format.IniFormat)
        window = CatalogWindow(fixture.catalog, settings=settings)
        window.setWindowTitle("DEMO · synthetic fixture · MD-06")
        window.tabs.setCurrentWidget(window.result_table)
        try:
            for theme, width in (("Paper", 720), ("Graphite", 1280)):
                window.theme.setCurrentText(theme)
                window.resize(width, 820)
                window.show()
                app.processEvents()
                if not window.grab().save(str(output / f"Results-{theme}-{width}.png")):
                    raise RuntimeError("Could not save screenshot")
        finally:
            window.close()
    finally:
        fixture.doCleanups()
    print("Synthetic screenshots saved to artifacts/md06")


if __name__ == "__main__":
    main()
