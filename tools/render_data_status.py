"""Synthetic MD-08 screenshots. No personal data or provider calls."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from capital_observatory.data_ui import DataStatusPanel, SourceEditor
from capital_observatory.request_queue import ProviderHttpError, ProviderNetworkError
from capital_observatory.ui import CatalogWindow
from tests.test_refresh import RefreshTests
from tests.test_source_routing import registry
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication([])
    output = ROOT / "artifacts/md08"
    output.mkdir(parents=True, exist_ok=True)
    case = RefreshTests()
    case.setUp()
    try:
        case.grant(); case.grant(case.b)
        case.a_loader.action = lambda _: (_ for _ in ()).throw(ProviderNetworkError("synthetic"))
        case.executor().refresh()
        case.clock.advance(2 * 86400)
        case.a_loader.action = lambda _: (_ for _ in ()).throw(ProviderHttpError(403))
        outcome = case.executor().refresh()
        window = CatalogWindow(case.catalog, settings=QSettings(str(case.root / "ui.ini"), QSettings.Format.IniFormat))
        window.setWindowTitle("DEMO · synthetic fixtures · MD-08")
        old = window.data_status_panel
        index = window.tabs.indexOf(old)
        window.tabs.removeTab(index)
        old.deleteLater()
        panel = DataStatusPanel(case.catalog, window, registry=registry(), clock=lambda: case.clock.now)
        window.data_status_panel = panel
        window.tabs.addTab(panel, "Состояние данных")
        window.refresh_completed(outcome)
        window.tabs.setCurrentWidget(panel)
        editor = SourceEditor(case.catalog, window, registry=registry())
        try:
            for theme, width in (("Paper", 720), ("Graphite", 1280)):
                window.theme.setCurrentText(theme)
                window.resize(width, 900)
                window.show()
                app.processEvents()
                window.grab().save(str(output / f"Status-{theme}-{width}.png"))
                panel.tabs.setCurrentWidget(panel.providers)
                app.processEvents()
                window.grab().save(str(output / f"Providers-{theme}-{width}.png"))
                panel.tabs.setCurrentWidget(panel.datasets)
                editor.resize(min(width, 960), 800)
                editor.show()
                editor.load_policy(0)
                app.processEvents()
                editor.grab().save(str(output / f"Editor-{theme}-{width}.png"))
                editor.hide()
        finally:
            editor.close()
            window.close()
    finally:
        case.doCleanups()
    print("Synthetic screenshots: artifacts/md08")


if __name__ == "__main__":
    main()
