"""Synthetic PF-01 directory and context screenshots; no personal data/network."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtWidgets import QApplication
from tests.test_portfolios import DirectoryUiTests
from tools.check import deny_network


def main():
    sys.dont_write_bytecode = True
    sys.addaudithook(deny_network)
    app = QApplication.instance() or QApplication([])
    case = DirectoryUiTests()
    case.setUp()
    output = ROOT / 'artifacts/pf01'
    output.mkdir(parents=True, exist_ok=True)
    try:
        d = case.directory
        a = d.create_portfolio('Образование детей — расходы к началу обучения', horizon_date='2040-09-01', goal='Целевые расходы')
        b = d.create_portfolio('Резерв семьи')
        v = d.create_portfolio('Учебная стратегия', kind='virtual')
        shared = d.create_account('Основной брокерский счёт', institution='Синтетический пример')
        bank = d.create_account('Банковский резерв', account_type='bank')
        model = d.create_account('Модельный счёт', account_type='virtual')
        for p, account in ((a, shared), (a, bank), (b, shared), (v, model)):
            d.link(p.id, account.id)
        window = case.window()
        panel = window.directory_panel
        window.tabs.setCurrentWidget(panel)
        window.setWindowTitle('DEMO · синтетические портфели и счета · PF-01')
        for theme, width in (('Paper', 720), ('Graphite', 1280)):
            window.theme.setCurrentText(theme)
            window.resize(width, 980)
            window.show()
            window.portfolio_selector.setCurrentIndex(0)
            panel.tabs.setCurrentIndex(0)
            app.processEvents()
            window.grab().save(str(output / f'Directory-{theme}-{width}.png'))
            window.portfolio_selector.setCurrentIndex(window.portfolio_selector.findData(a.id))
            panel.tabs.setCurrentIndex(2)
            app.processEvents()
            window.grab().save(str(output / f'Links-{theme}-{width}.png'))
            window.portfolio_selector.setCurrentIndex(window.portfolio_selector.findData(v.id))
            app.processEvents()
            window.grab().save(str(output / f'Virtual-{theme}-{width}.png'))
            panel.open_editor('portfolio', a)
            app.processEvents()
            panel.editor.grab().save(str(output / f'Editor-{theme}-{width}.png'))
            panel.editor.reject()
    finally:
        case.doCleanups()
    print('Synthetic screenshots: artifacts/pf01')


if __name__ == '__main__':
    main()
