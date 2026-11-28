"""Render the MD-01 UI with synthetic test data for local visual inspection."""
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from capital_observatory.catalog import Catalog
from capital_observatory.ui import CatalogWindow
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication([])
    output = ROOT / "artifacts/md01"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        with Catalog(Path(temporary) / "demo.sqlite3", create=True) as catalog:
            settings = QSettings(str(Path(temporary) / "settings.ini"), QSettings.Format.IniFormat)
            window = CatalogWindow(catalog, settings=settings)
            window.setWindowTitle("DEMO · synthetic test fixture · MD-01")
            window.load_preview(ROOT / "tests/fixtures/catalog_legacy.json")
            window.apply_preview()
            for theme, width in (("Paper", 1280), ("Graphite", 1280), ("Paper", 720)):
                window.theme.setCurrentText(theme)
                window.resize(width, 820)
                window.show()
                app.processEvents()
                if not window.grab().save(str(output / f"{theme}-{width}.png")):
                    raise RuntimeError("Could not save screenshot")
            window.close()
    print("Synthetic screenshots saved to artifacts/md01")


if __name__ == "__main__":
    main()
