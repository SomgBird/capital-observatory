"""Synthetic S1.1 screenshots; no provider connections or personal inputs."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtWidgets import QApplication
from tests.test_portfolio_view import PortfolioUiTests, NOW
from tools.check import deny_network
from datetime import timedelta


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication.instance() or QApplication([])
    case = PortfolioUiTests()
    case.setUp()
    output = ROOT / 'artifacts/s11'
    output.mkdir(parents=True, exist_ok=True)
    try:
        case.save_equities(price_day=NOW.date() - timedelta(days=4))
        window, panel = case.panel()
        window.setWindowTitle('DEMO · синтетические позиции · S1.1')
        case.bind(panel)
        window.tabs.setCurrentWidget(panel)
        for theme, width in (('Paper', 720), ('Graphite', 1280)):
            window.theme.setCurrentText(theme)
            window.resize(width, 980)
            window.show()
            panel.evaluate()
            for widget, name in ((panel.positions, 'Positions'), (panel.evidence, 'Evidence'), (panel.mapping, 'Mapping')):
                panel.tabs.setCurrentWidget(widget)
                app.processEvents()
                window.grab().save(str(output / f'{name}-{theme}-{width}.png'))
            panel.acknowledge.setChecked(True)
            panel.calculate_plan()
            app.processEvents()
            window.grab().save(str(output / f'Plan-{theme}-{width}.png'))
    finally:
        case.doCleanups()
    print('Synthetic screenshots: artifacts/s11')


if __name__ == '__main__':
    main()
