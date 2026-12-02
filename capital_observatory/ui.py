"""Qt local views with explicit import and gated startup/manual refresh worker."""
import sqlite3
import os
import hashlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QThread, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QComboBox, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QPushButton,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.legacy_market import preview_legacy_market, apply_legacy_market
from capital_observatory.market_data import MarketStore


THEMES = {
    "Paper": dict(background="#F5F2E9", surface="#EAE7DC", text="#262E30",
                  muted="#545B56", border="#D0CEC4", accent="#805247", focus="#536C86"),
    "Graphite": dict(background="#191F21", surface="#20282A", text="#E4E5DC",
                     muted="#9CA6A4", border="#3D4848", accent="#D5AA75", focus="#8FA9C2"),
}

FIELD_NAMES = {"price": "Цена", "accrued_interest": "НКД", "face_value": "Номинал",
               "yield_pct": "Доходность", "turnover": "Оборот", "lot_size": "Размер лота"}
UNIT_NAMES = {"unknown": "единица неизвестна", "percent_of_face": "% номинала",
              "percent_per_year": "% годовых", "currency_per_security": "за бумагу",
              "currency_amount": "сумма", "securities_per_lot": "бумаг/лот"}
QUALITY_NAMES = {"verified": "проверено", "legacy_unverified": "legacy: не проверено", "incomplete": "неполно"}


def local_time(value):
    # Display convention for this local release; storage always keeps UTC.
    return value.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S МСК") if value else "неизвестно"


def configure_fonts():
    # Qt's Windows offscreen platform has no system font database. Use installed
    # local fonts there as well; no downloads or bundled unlicensed resources.
    if not QFontDatabase.families() and os.name == "nt":
        directory = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for filename in ("segoeui.ttf", "georgia.ttf", "consola.ttf"):
            path = directory / filename
            if path.is_file():
                QFontDatabase.addApplicationFont(str(path))


def fill_table(table, rows, *, sortable=True):
    table.setSortingEnabled(False)
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem("—" if value is None else str(value))
            item.setToolTip(item.text())
            table.setItem(i, j, item)
    table.setSortingEnabled(sortable)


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


class RefreshWorker(QThread):
    outcome = Signal(object)
    failed = Signal(str)

    def __init__(self, path, trigger, factory, parent=None, *, backfill=None):
        super().__init__(parent)
        self.path, self.trigger, self.factory = path, trigger, factory
        self.backfill = backfill

    def run(self):
        try:
            with Catalog(self.path) as catalog:
                executor = self.factory(catalog)
                if self.backfill is not None:
                    result = executor.backfill(*self.backfill)
                else:
                    result = executor.startup() if self.trigger == "automatic" else executor.refresh()
                self.outcome.emit(result)
        except Exception as exc:
            # No arbitrary transport text, URLs or credentials in UI/logs.
            self.failed.emit(type(exc).__name__)


class CatalogWindow(QMainWindow):
    def __init__(self, catalog, *, settings=None, refresh_factory=None):
        super().__init__()
        configure_fonts()
        self.catalog, self.preview, self.market_preview = catalog, None, None
        from capital_observatory.refresh import RefreshExecutor
        self.refresh_factory = refresh_factory or RefreshExecutor
        self.refresh_worker = None
        self._startup_checked = False
        self.settings = settings if settings is not None else QSettings("CapitalObservatory", "Catalog")
        self.setWindowTitle("Capital Observatory · Инструменты и рыночные данные")
        self.resize(1280, 820)
        self.setMinimumSize(720, 560)
        content = QWidget()
        self.setCentralWidget(content)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        title = QLabel("Инструменты и рыночные данные")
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
        self.market_import_button = QPushButton("Предпросмотр рыночного кэша…")
        self.market_import_button.clicked.connect(self.choose_market_file)
        header.addWidget(self.market_import_button)
        layout.addLayout(header)
        note = QLabel("Общий каталог для всех портфелей · просмотр из локальной БД")
        note.setObjectName("muted")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.current_portfolio_id = None
        self.context_key = 'portfolio_context/' + hashlib.sha256(str(catalog.path).encode('utf-8')).hexdigest()[:24]
        context_row = QHBoxLayout()
        context_row.addWidget(QLabel('Контекст'))
        self.portfolio_selector = QComboBox()
        self.portfolio_selector.setAccessibleName('Текущий портфель или все реальные портфели')
        self.portfolio_selector.setMinimumContentsLength(15)
        self.portfolio_selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.portfolio_selector.addItem('Все реальные портфели', None)
        self.portfolio_selector.setEnabled(catalog.schema_version >= 8)
        self.portfolio_selector.currentIndexChanged.connect(lambda index: self.change_context(index, persist=True))
        context_row.addWidget(self.portfolio_selector, 1)
        layout.addLayout(context_row)
        refresh_row = QHBoxLayout()
        self.refresh_button = QPushButton("Обновить рыночные данные")
        self.refresh_button.setEnabled(catalog.schema_version >= 6)
        self.refresh_button.clicked.connect(lambda: self.start_refresh("manual"))
        refresh_row.addWidget(self.refresh_button)
        self.refresh_status = QLabel("Обновление: только выбранный охват и подтверждённый доступ")
        self.refresh_status.setWordWrap(True)
        refresh_row.addWidget(self.refresh_status, 1)
        layout.addLayout(refresh_row)
        self.market_dates = QLabel()
        self.market_dates.setWordWrap(True)
        self.market_dates.setAccessibleName("Даты локальных рыночных наблюдений")
        layout.addWidget(self.market_dates)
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
        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(lambda index: self.search.setEnabled(index == 0))
        self.tabs.addTab(self.table, "Инструменты")
        self.market_table = make_table(["Листинг", "Источник", "Поле", "Значение", "Единица / валюта", "Дата наблюдения", "Получено", "Качество / отсутствие"])
        self.daily_table = make_table(["Листинг", "Источник", "Поле", "Значение", "Единица / валюта", "Сессия", "Статус / версия", "Получено"])
        self.fx_table = make_table(["Источник", "Пара", "Курс за 1 ед.", "Действует с", "Получено", "Качество / версия"])
        for table, title in ((self.market_table, "Последние значения"), (self.daily_table, "Дневные данные"), (self.fx_table, "FX")):
            table.setAccessibleName(title)
            table.setColumnWidth(0, 220)
            table.setColumnWidth(1, 200)
            self.tabs.addTab(table, title)
        for table in (self.market_table, self.daily_table):
            for index, width in enumerate((220, 250, 140, 200, 180, 210, 210, 300)):
                table.setColumnWidth(index, width)
        for index, width in enumerate((280, 110, 220, 140, 240, 230)):
            self.fx_table.setColumnWidth(index, width)
        self.result_table = make_table(["Листинг / пара", "Набор / политика", "Назначен", "Получен от",
                                        "Результат / резерв", "Проверено", "Подробности"])
        self.result_table.setAccessibleName("Происхождение результатов проверки")
        for index, width in enumerate((220, 150, 200, 200, 220, 240, 420)):
            self.result_table.setColumnWidth(index, width)
        self.tabs.addTab(self.result_table, "Происхождение")
        self.tabs.setTabEnabled(self.tabs.indexOf(self.result_table), catalog.schema_version >= 5)
        self.tabs.setTabToolTip(self.tabs.indexOf(self.result_table), "История проверок и источников; требуется схема v5")
        self.history_panel = QWidget()
        history_layout = QVBoxLayout(self.history_panel)
        self.history_info = QLabel("Календарь не настроен. Настройка: history-calendar-preview / history-calendar-apply.")
        self.history_info.setWordWrap(True)
        history_layout.addWidget(self.history_info)
        controls = QHBoxLayout()
        self.history_listing = QComboBox()
        self.history_listing.setAccessibleName("Листинг для загрузки истории")
        self.history_listing.setMinimumContentsLength(12)
        self.history_listing.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        controls.addWidget(self.history_listing, 1)
        self.history_from, self.history_till = QLineEdit(), QLineEdit()
        for widget, label in ((self.history_from, "С даты"), (self.history_till, "По дату")):
            widget.setPlaceholderText(label + " YYYY-MM-DD")
            widget.setAccessibleName(label + " истории")
            widget.setMaximumWidth(150)
            controls.addWidget(widget)
        self.backfill_button = QPushButton("Загрузить / продолжить")
        self.backfill_button.clicked.connect(self.start_backfill)
        controls.addWidget(self.backfill_button)
        history_layout.addLayout(controls)
        self.history_table = make_table(["Листинг", "Источник", "С даты", "По дату", "Подтверждено по", "Календарь", "Проверено"])
        self.history_table.setAccessibleName("Сохранённые диапазоны дневной истории")
        for index, width in enumerate((220, 200, 130, 130, 160, 100, 240)):
            self.history_table.setColumnWidth(index, width)
        history_layout.addWidget(self.history_table)
        self.tabs.addTab(self.history_panel, "Загрузка истории")
        self.tabs.setTabEnabled(self.tabs.indexOf(self.history_panel), catalog.schema_version >= 7)
        self.data_status_panel = None
        if catalog.schema_version >= 6:
            from capital_observatory.data_ui import DataStatusPanel
            self.data_status_panel = DataStatusPanel(catalog, self)
            self.tabs.addTab(self.data_status_panel, "Состояние данных")
        self.portfolio_panel = None
        if catalog.schema_version >= 2:
            from capital_observatory.portfolio_ui import PortfolioPanel
            self.portfolio_panel = PortfolioPanel(catalog, self)
            self.tabs.addTab(self.portfolio_panel, "Позиции и покупки")
        self.directory_panel = None
        if catalog.schema_version >= 8:
            from capital_observatory.directory_ui import DirectoryPanel
            self.directory_panel = DirectoryPanel(catalog, self)
            self.directory_panel.changed.connect(self.reload_context)
            self.tabs.addTab(self.directory_panel, 'Портфели и счета')
        else:
            directory_note = QLabel('Портфели и счета: требуется явная миграция копии БД до v8 с резервной копией. См. README.')
            directory_note.setWordWrap(True)
            directory_note.setMargin(12)
            self.tabs.addTab(directory_note, 'Портфели и счета')
        layout.addWidget(self.tabs, 2)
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
        self.footer = QLabel()
        self.footer.setObjectName("muted")
        self.footer.setWordWrap(True)
        layout.addWidget(self.footer)
        self._directory_visible = False
        self._preview_table_was_visible = False
        self.tabs.currentChanged.connect(self.update_page_controls)
        self.set_theme(self.theme.currentText())
        self.reload()
        self.reload_context(initial=True)

    def update_page_controls(self, *_):
        directory = self.directory_panel is not None and self.tabs.currentWidget() is self.directory_panel
        for widget in (self.search, self.summary, self.preview_status, self.apply_button,
                       self.import_button, self.market_import_button):
            widget.setVisible(not directory)
        if directory and not self._directory_visible:
            self._preview_table_was_visible = not self.preview_table.isHidden()
            self.preview_table.hide()
        elif self._directory_visible and not directory:
            self.preview_table.setVisible(self._preview_table_was_visible)
        self._directory_visible = directory

    def reload_context(self, *, initial=False):
        if self.directory_panel is None:
            return
        from capital_observatory.directory_ui import KINDS, STATUSES
        previous = self.settings.value(self.context_key, '') if initial else self.current_portfolio_id
        self.portfolio_selector.blockSignals(True)
        self.portfolio_selector.clear()
        self.portfolio_selector.addItem('Все реальные портфели', None)
        for p in self.directory_panel.directory.portfolios():
            self.portfolio_selector.addItem(f'{KINDS[p.kind]} · {p.name} · {STATUSES[p.status]} · {p.id[:8]}', p.id)
        index = self.portfolio_selector.findData(previous)
        self.portfolio_selector.setCurrentIndex(index if index >= 0 else 0)
        self.portfolio_selector.blockSignals(False)
        if previous and index < 0:
            self.settings.setValue(self.context_key, '')
        self.change_context(self.portfolio_selector.currentIndex(), persist=False)

    def change_context(self, index, *, persist=False):
        if self.directory_panel is None:
            return
        identity = self.portfolio_selector.itemData(index)
        self.directory_panel.set_context(identity)
        identity = self.directory_panel.context_id
        if identity != self.portfolio_selector.itemData(index):
            self.portfolio_selector.blockSignals(True)
            self.portfolio_selector.setCurrentIndex(0)
            self.portfolio_selector.blockSignals(False)
            persist = True
        changed = identity != self.current_portfolio_id
        self.current_portfolio_id = identity
        if persist:
            self.settings.setValue(self.context_key, identity or '')
        if self.portfolio_panel is not None:
            tab = self.tabs.indexOf(self.portfolio_panel)
            if changed:
                self.portfolio_panel.invalidate()
            if identity is not None and self.tabs.currentWidget() is self.portfolio_panel:
                self.tabs.setCurrentWidget(self.directory_panel)
            self.tabs.setTabEnabled(tab, identity is None)
            self.tabs.setTabToolTip(tab, 'Переходный файл вне портфелей; доступен в общем контексте до импорта в ledger')

    def startup_refresh(self):
        # Called once by the application entry point, never by reads/show/theme.
        if not self._startup_checked:
            self._startup_checked = True
            self.start_refresh("automatic")

    def start_backfill(self):
        request = self.history_listing.currentData()
        try:
            first, last = date.fromisoformat(self.history_from.text()), date.fromisoformat(self.history_till.text())
            if request is None or first > last:
                raise ValueError()
        except ValueError:
            self.refresh_status.setText("Выберите daily-листинг и диапазон YYYY-MM-DD: начало не позже конца.")
            return
        self.start_refresh("backfill", backfill=(request, first, last))

    def start_refresh(self, trigger, *, backfill=None):
        if self.catalog.schema_version < 6:
            self.refresh_status.setText("Для обновления нужна явная миграция до v6 с backup")
            return
        if self.refresh_worker is not None:
            return
        from capital_observatory.refresh import RefreshSettings, RefreshOutcome
        if backfill is None and not RefreshSettings(self.catalog).scope()[1]:
            self.refresh_completed(RefreshOutcome("scope_empty"))
            return
        self.refresh_button.setEnabled(False)
        self.backfill_button.setEnabled(False)
        self.refresh_status.setText("Обновляется… Сохранённые данные доступны для просмотра.")
        self.refresh_worker = RefreshWorker(self.catalog.path, trigger, self.refresh_factory, self, backfill=backfill)
        self.refresh_worker.outcome.connect(self.refresh_completed)
        self.refresh_worker.failed.connect(self.refresh_failed)
        self.refresh_worker.finished.connect(self.refresh_finished)
        self.refresh_worker.start()

    def refresh_completed(self, outcome):
        labels = {"success": "Успешно", "partial": "Частично; сохранены прежние данные для ошибочных наборов",
                  "error": "Ошибка; используются сохранённые данные", "scope_empty": "Охват не выбран (refresh-scope)",
                  "not_due": "24 часа ещё не истекли; следующая проверка при запуске",
                  "provider_paused": "Источник приостановлен; автоматический повтор в сеансе не назначен",
                  "manual_interval": "Повтор доступен после минимального интервала",
                  "existing": "Общий запуск уже выполняется", "startup_already_checked": "Проверка запуска уже выполнена"}
        text = labels.get(outcome.status or outcome.disposition, outcome.disposition)
        if outcome.run_id:
            text += f" · запуск {outcome.run_id}"
        if outcome.due_at:
            text += " · допуск с " + local_time(datetime.fromisoformat(outcome.due_at))
        if self.refresh_worker is not None and self.refresh_worker.trigger == "backfill":
            text += " · до 31 дня за запуск; продолжение — той же кнопкой. Общая дата обновления не меняется."
        self.refresh_status.setText(text)
        self.reload()

    def refresh_failed(self, error):
        self.refresh_status.setText(f"Обновление прервано ({error}). Сохранённые данные доступны; подробности в sync-status.")
        self.reload()

    def refresh_finished(self):
        worker, self.refresh_worker = self.refresh_worker, None
        if worker is not None:
            worker.deleteLater()
        self.refresh_button.setEnabled(True)
        self.backfill_button.setEnabled(True)

    def closeEvent(self, event):
        if self.refresh_worker is not None and self.refresh_worker.isRunning():
            self.refresh_status.setText("Дождитесь окончания текущего обновления перед закрытием.")
            event.ignore()
            return
        super().closeEvent(event)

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
        self.reload_market()

    def reload_market(self):
        if self.data_status_panel is not None:
            self.data_status_panel.reload()
        self.market_import_button.setEnabled(self.catalog.schema_version >= 2)
        if self.catalog.schema_version < 2:
            self.footer.setText("Схема v1: рыночное хранилище требует команды migrate --apply. Данные справочника доступны.")
            return
        store = MarketStore(self.catalog)
        sources = {item.id: item.name for item in store.sources()}
        listings = {item.id: f"{item.venue}/{item.board}/{item.symbol}" for item in self.catalog.listings()}
        if self.catalog.schema_version >= 7:
            from capital_observatory.history import HistorySettings
            from capital_observatory.refresh import RefreshSettings
            history = HistorySettings(self.catalog, clock=lambda: datetime.now(timezone.utc))
            config = history.configuration()
            self.history_info.setText(
                f"Календарь v{config['base_version']} · настроено листингов: {len(config['entries'])}. "
                "До 31 дня за ручной запуск; повторите тот же диапазон для продолжения. "
                "Даты — YYYY-MM-DD. Права источника подтверждаются отдельно; настройка календаря — через CLI.")
            selected = self.history_listing.currentData()
            self.history_listing.clear()
            for request in RefreshSettings(self.catalog).scope()[1]:
                if request.dataset == "daily":
                    self.history_listing.addItem(listings.get(request.target, request.target), request)
                    if request == selected:
                        self.history_listing.setCurrentIndex(self.history_listing.count() - 1)
            import json
            fill_table(self.history_table, [(listings.get(json.loads(r["mapping_json"])["target"]),
                sources.get(r["source_id"]), r["from_date"], r["till_date"], r["confirmed_through"],
                r["calendar_version"], local_time(datetime.fromisoformat(r["checked_at"]))) for r in history.ranges()])
        if self.catalog.schema_version >= 5:
            from capital_observatory.market_results import MarketResults
            labels = {"updated": "сохранено", "unchanged": "без новых данных", "error": "ошибка",
                      "pending": "ожидает", "interrupted": "прервано"}
            fill_table(self.result_table, [(
                listings.get(r["request"]["target"], r["request"]["target"]),
                f"{r['request']['dataset']} / v{r['configuration_version']}",
                sources.get(r["selected_source_id"]), sources.get(r["actual_source_id"]),
                labels[r["status"]] + (" / резерв: временная недоступность" if r["fallback_reason"] else ""),
                local_time(datetime.fromisoformat(r["finished_at"])) if r["finished_at"] else None,
                "; ".join([r["error_code"] or "", *r["warnings"]]).strip("; ") or "—"
            ) for r in MarketResults(self.catalog).history()])
        latest = store.latest()
        from capital_observatory.data_ui import date_range
        price_dates = sorted({q.quote.observed_at.isoformat() if q.quote.observed_at else q.quote.market_date.isoformat()
                              for q in latest if q.quote.field == "price" and q.quote.value is not None
                              and (q.quote.observed_at or q.quote.market_date)})
        unknown_dates = sum(q.quote.field == "price" and q.quote.value is not None
                            and not (q.quote.observed_at or q.quote.market_date) for q in latest)
        daily_dates = sorted({q.session_date.isoformat() for q in store.daily() if q.quote.value is not None})
        self.market_dates.setText("Локальные котировки на: " + date_range(price_dates, unknown_dates)
                                 + (" · Дневная история: " + date_range(daily_dates) if daily_dates else ""))
        latest_rows, daily_rows = [], []
        for item in latest:
            q = item.quote
            observed = local_time(q.observed_at) if q.observed_at else (q.market_date.isoformat() if q.market_date else "неизвестно")
            latest_rows.append((listings[q.listing_id], sources[item.source_id], FIELD_NAMES[q.field],
                                q.value, f"{UNIT_NAMES[q.unit]} {q.currency or ''}".strip(), observed,
                                local_time(q.retrieved_at), q.missing_reason or QUALITY_NAMES[q.quality]))
        for item in store.daily():
            q = item.quote
            daily_rows.append((listings[q.listing_id], sources[item.source_id], FIELD_NAMES[q.field],
                               q.value, f"{UNIT_NAMES[q.unit]} {q.currency or ''}".strip(), item.session_date,
                               f"{'подтверждено' if item.finality == 'confirmed' else 'предварительно'} / v{item.revision}; {q.missing_reason or QUALITY_NAMES[q.quality]}",
                               local_time(q.retrieved_at)))
        fill_table(self.market_table, latest_rows)
        fill_table(self.daily_table, daily_rows)
        fill_table(self.fx_table, [(sources[item.source_id], f"{item.fx.base_currency}/{item.fx.quote_currency}",
                                   item.fx.rate, item.fx.rate_date, local_time(item.fx.retrieved_at),
                                   f"{QUALITY_NAMES[item.fx.quality]} / v{item.revision}") for item in store.fx_rates()])
        for table, column in ((self.market_table, 3), (self.daily_table, 3), (self.fx_table, 2)):
            for row in range(table.rowCount()):
                table.item(row, column).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        imports = store.imports()
        imported = local_time(datetime.fromisoformat(imports[-1]["imported_at"])) if imports else "нет"
        status = "Сохранённые данные; актуальность не подтверждена" if latest or daily_rows or store.fx_rates() else "Рыночных данных нет"
        sync = "Последнее успешное обновление: нет — синхронизация ещё не подключена."
        if self.catalog.schema_version >= 4:
            from capital_observatory.sync import RefreshCoordinator
            state = RefreshCoordinator(self.catalog).status()
            labels = {"never": "не выполнялось", "running": "обновляется", "success": "успешно",
                      "partial": "частично", "error": "ошибка", "interrupted": "прервано"}
            def date_label(value):
                return local_time(datetime.fromisoformat(value)) if value else "нет"
            sync = (f"Последнее успешное обновление: {date_label(state['last_success_at'])}. "
                    f"Попытка: {date_label(state['last_attempt_at'])}; {labels[state['last_status']]}. " +
                    ("Обновление требует выбранного охвата и подтверждения доступа." if self.catalog.schema_version >= 6
                     else "Сетевая синхронизация ещё не подключена."))
        self.footer.setText(f"{status}. Локальный импорт: {imported}. {sync} Дата получения не является датой цены.")

    def choose_market_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Сохранённый legacy-кэш", "", "JSON (*.json)")
        if path:
            self.load_market_preview(path)

    def load_market_preview(self, path):
        self.preview, self.market_preview = None, None
        self.apply_button.setEnabled(False)
        self.preview_table.hide()
        try:
            self.market_preview = preview_legacy_market(self.catalog, path)
            preview = self.market_preview
            self.preview_table.setColumnCount(5)
            self.preview_table.setHorizontalHeaderLabels(["Листинг / пара", "Поле", "Значение", "Дата / получение", "Качество / предупреждение"])
            rows = [(q.listing_id, FIELD_NAMES[q.field], q.value, local_time(q.retrieved_at),
                     q.missing_reason or "Дата цены / единица цены не подтверждены") for q in preview.quotes]
            rows += [(f"{fx.base_currency}/{fx.quote_currency}", "FX за 1 ед.", fx.rate, fx.rate_date, "legacy: не проверено") for fx in preview.fx]
            fill_table(self.preview_table, rows)
            self.preview_table.show()
            self.preview_status.setText(f"Кэш: {len(preview.quotes)} полей, {len(preview.fx)} курсов. "
                                        f"Предупреждений: {len(preview.warnings)}. "
                                        "История daily и дата успешной синхронизации не создаются.")
            self.preview_status.setToolTip("\n".join(preview.warnings))
            self.apply_button.setText("Перенести рыночный кэш на эту копию БД")
            self.apply_button.setEnabled(True)
        except (CatalogError, OSError, sqlite3.Error) as exc:
            self.preview_status.setText(f"Предпросмотр не выполнен: {exc}")

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Исходный legacy JSON", "", "JSON (*.json)")
        if path:
            self.load_preview(path)

    def load_preview(self, path):
        self.preview, self.market_preview = None, None
        self.preview_table.setHorizontalHeaderLabels(["Тикер", "UUID инструмента", "Режим / лот", "Действие", "Предупреждения / конфликты"])
        self.apply_button.setText("Перенести справочник на эту копию БД")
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
        if self.market_preview is not None:
            self.apply_button.setEnabled(False)
            try:
                backup, changed = apply_legacy_market(self.catalog, self.market_preview)
                self.preview_status.setText(f"Локальный кэш перенесён: {changed} полей/курсов. Резервная копия: {backup}")
                self.market_preview = None
                self.reload_market()
                self.tabs.setCurrentWidget(self.market_table)
            except (CatalogError, OSError, sqlite3.Error) as exc:
                self.preview_status.setText(f"Импорт не выполнен: {exc}. Повторите предпросмотр.")
            return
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
    window.startup_refresh()
    return app.exec()
