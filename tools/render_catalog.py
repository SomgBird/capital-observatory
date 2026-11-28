"""Render the MD-01 UI with synthetic test data for local visual inspection."""
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime, date, UTC
from decimal import Decimal

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from capital_observatory.catalog import Catalog
from capital_observatory.ui import CatalogWindow
from capital_observatory.market_data import MarketStore, QuoteValue, DailyValue
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication([])
    output = ROOT / "artifacts/md01"
    output.mkdir(parents=True, exist_ok=True)
    market_output = ROOT / "artifacts/md02"
    market_output.mkdir(parents=True, exist_ok=True)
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
            # MD-02 views use a separate, explicitly synthetic market fixture.
            fixture = ROOT / "tests/fixtures/market_legacy.json"
            window.load_market_preview(fixture)
            window.apply_preview()
            # A standalone synthetic daily observation exercises the daily UI;
            # importing legacy latest never creates daily records.
            store = MarketStore(catalog)
            source = store.add_source("demo-daily", "DEMO: синтетический daily")
            listing = catalog.listings()[0]
            q = QuoteValue(listing_id=listing.id, field="price", value=Decimal("100.25"),
                           unit="currency_per_security", currency="RUB", market_date=date(2026,11,25),
                           retrieved_at=datetime(2026,11,26,tzinfo=UTC), quality="verified")
            store.save(source.id, daily=(DailyValue(q, date(2026,11,25), "confirmed"),))
            window.reload_market()
            for theme, width, tab in (("Paper",1280,window.market_table), ("Graphite",1280,window.fx_table),
                                      ("Paper",720,window.market_table), ("Graphite",1280,window.daily_table)):
                window.theme.setCurrentText(theme)
                window.resize(width,820)
                window.tabs.setCurrentWidget(tab)
                app.processEvents()
                if not window.grab().save(str(market_output / f"Market-{theme}-{width}-{window.tabs.currentIndex()}.png")):
                    raise RuntimeError("Could not save screenshot")
            window.close()
    print("Synthetic screenshots saved to artifacts/md01 and artifacts/md02")


if __name__ == "__main__":
    main()
