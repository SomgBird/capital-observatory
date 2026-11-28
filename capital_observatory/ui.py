"""Qt catalogue slice. Reads local SQLite; imports only an explicitly chosen file."""
import sqlite3
import os
from pathlib import Path

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QComboBox, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from capital_observatory.catalog import CatalogError


THEMES = {
    "Paper": dict(background="#F5F2E9", surface="#EAE7DC", text="#262E30",
                  muted="#545B56", border="#D0CEC4", accent="#805247", focus="#536C86"),
    "Graphite": dict(background="#191F21", surface="#20282A", text="#E4E5DC",
                     muted="#9CA6A4", border="#3D4848", accent="#D5AA75", focus="#8FA9C2"),
}


def configure_fonts():
    # Qt's Windows offscreen platform has no system font database. Use installed
    # local fonts there as well; no downloads or bundled unlicensed resources.
    if not QFontDatabase.families() and os.name == "nt":
        directory = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for filename in ("segoeui.ttf", "georgia.ttf", "consola.ttf"):
            path = directory / filename
            if path.is_file():
                QFontDatabase.addApplicationFont(str(path))


def fill_table(table, rows):
    table.setSortingEnabled(False)
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem("—" if value is None else str(value))
            item.setToolTip(item.text())
            table.setItem(i, j, item)
    table.setSortingEnabled(True)


def make_table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setWordWrap(False)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(32)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    table.horizontalHeader().setStretchLastSection(True)
    return table


class CatalogWindow(QMainWindow):
    def __init__(self, catalog, *, settings=None):
        super().__init__()
        configure_fonts()
        self.catalog, self.preview = catalog, None
        self.settings = settings if settings is not None else QSettings("CapitalObservatory", "Catalog")
        self.setWindowTitle("Capital Observatory · Справочник инструментов")
        self.resize(1280, 820)
        self.setMinimumSize(720, 560)
        content = QWidget()
        self.setCentralWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        title = QLabel("Справочник инструментов")
        title.setObjectName("title")
        title.setWordWrap(True)
        layout.addWidget(title)
        header = QHBoxLayout()
        header.addWidget(QLabel("Тема"))
        self.theme = QComboBox()
        self.theme.addItems(THEMES)
        self.theme.setAccessibleName("Тема оформления")
        self.theme.setCurrentText(self.settings.value("theme", "Paper"))
        self.theme.currentTextChanged.connect(self.set_theme)
        header.addWidget(self.theme)
        header.addStretch()
        self.import_button = QPushButton("Предпросмотр импорта JSON…")
        self.import_button.clicked.connect(self.choose_file)
        header.addWidget(self.import_button)
        layout.addLayout(header)
        note = QLabel("Общий каталог для всех портфелей · локальная БД · сетевых запросов нет")
        note.setObjectName("muted")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по имени, ISIN, UUID, тикеру или режиму")
        self.search.setAccessibleName("Поиск инструментов")
        self.search.textChanged.connect(self.reload)
        layout.addWidget(self.search)
        self.summary = QLabel()
        layout.addWidget(self.summary)
        self.table = make_table(["Название", "Тип", "ISIN", "UUID инструмента", "Листинги"])
        self.table.setColumnWidth(0, 260)
        self.table.setColumnWidth(3, 300)
        self.table.setAccessibleName("Общий справочник инструментов")
        layout.addWidget(self.table, 2)
        self.preview_status = QLabel("Импорт: выберите исходный файл для предпросмотра. Позиции и деньги не переносятся.")
        self.preview_status.setWordWrap(True)
        layout.addWidget(self.preview_status)
        self.preview_table = make_table(["Тикер", "UUID инструмента", "Режим / лот", "Действие", "Предупреждения / конфликты"])
        self.preview_table.setColumnWidth(1, 300)
        self.preview_table.setColumnWidth(4, 400)
        self.preview_table.setAccessibleName("Предпросмотр переноса справочника")
        self.preview_table.hide()
        layout.addWidget(self.preview_table, 2)
        self.apply_button = QPushButton("Перенести справочник на эту копию БД")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self.apply_preview)
        layout.addWidget(self.apply_button)
        self.footer = QLabel("Котировки и время успешного обновления отсутствуют: рыночный модуль ещё не подключён.")
        self.footer.setObjectName("muted")
        self.footer.setWordWrap(True)
        layout.addWidget(self.footer)
        self.set_theme(self.theme.currentText())
        self.reload()

    def set_theme(self, name):
        colors = THEMES.get(name, THEMES["Paper"])
        self.setStyleSheet("""
            QWidget {{ background: {background}; color: {text}; font-family: 'IBM Plex Sans', 'Segoe UI'; font-size: 13px; }}
            QLabel#title {{ font-family: 'IBM Plex Serif', 'Georgia'; font-size: 28px; }}
            QLabel#muted {{ color: {muted}; }}
            QLineEdit, QComboBox, QPushButton {{ background: {surface}; border: 1px solid {border}; padding: 8px; }}
            QPushButton:disabled {{ color: {muted}; }}
            QLineEdit:focus, QPushButton:focus, QComboBox:focus, QTableWidget:focus {{ border: 2px solid {focus}; }}
            QTableWidget {{ background: {background}; gridline-color: {border}; border: 1px solid {border}; }}
            QHeaderView::section {{ background: {surface}; color: {text}; border: 0; border-bottom: 1px solid {border}; padding: 8px; }}
            QTableWidget::item:selected {{ background: {accent}; color: {background}; }}
        """.format(**colors))
        self.settings.setValue("theme", name)

    def reload(self, *_):
        listings = {}
        for item in self.catalog.listings():
            listings.setdefault(item.instrument_id, []).append(f"{item.venue}/{item.board}/{item.symbol}")
        query = self.search.text().casefold()
        rows = []
        instruments = self.catalog.instruments()
        for item in instruments:
            row = (item.name, "неизвестен" if item.kind == "unknown" else item.kind,
                   item.isin, item.id, "; ".join(listings.get(item.id, [])) or "нет данных")
            if query in " ".join(str(v or "") for v in row).casefold():
                rows.append(row)
        fill_table(self.table, rows)
        self.summary.setText(f"Инструментов: {len(instruments)} · показано: {len(rows)}" if instruments
                             else "Нет данных. Добавьте справочник через предпросмотр импорта JSON.")

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Исходный legacy JSON", "", "JSON (*.json)")
        if path:
            self.load_preview(path)

    def load_preview(self, path):
        self.preview = None
        self.apply_button.setEnabled(False)
        self.preview_table.hide()
        try:
            self.preview = self.catalog.preview_legacy(path)
            rows = []
            for row in self.preview.rows:
                listing = row.listing
                action = "создать" if row.new_instrument else "связать / сохранить"
                if row.conflicts:
                    action = "КОНФЛИКТ"
                rows.append((row.ticker, row.instrument.id,
                             f"{listing.board} / {listing.lot_size or 'неизвестен'}" if listing else None,
                             action, "; ".join(row.conflicts + row.warnings)))
            fill_table(self.preview_table, rows)
            self.preview_table.show()
            self.preview_status.setText(f"Строк: {len(rows)} · конфликтов: {len(self.preview.conflicts)}. "
                                        "UUID новых инструментов будут сохранены при применении. "
                                        "Типы неизвестны; цены, позиции, цели и деньги не импортируются.")
            self.apply_button.setEnabled(bool(rows) and not self.preview.conflicts)
        except (CatalogError, OSError, sqlite3.Error) as exc:
            self.preview_status.setText(f"Предпросмотр не выполнен: {exc}")

    def apply_preview(self):
        if self.preview is None:
            return
        self.apply_button.setEnabled(False)
        try:
            backup = self.catalog.apply_legacy(self.preview)
            self.preview_status.setText(f"Справочник перенесён. Резервная копия БД: {backup}")
            self.preview = None
            self.reload()
        except (CatalogError, OSError, sqlite3.Error) as exc:
            self.preview_status.setText(f"Импорт не выполнен: {exc}. Повторите предпросмотр.")


def run(catalog):
    app = QApplication.instance() or QApplication([])
    window = CatalogWindow(catalog)
    window.show()
    return app.exec()
