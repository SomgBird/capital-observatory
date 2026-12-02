"""Qt diagnostics and versioned source editor. All reads are local."""
from dataclasses import replace
from datetime import datetime
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QPushButton, QScrollArea, QTabWidget, QVBoxLayout, QWidget,
)

from capital_observatory.catalog import CatalogError, KINDS
from capital_observatory.data_status import DataStatus
from capital_observatory.market_data import MarketStore
from capital_observatory.source_routing import (
    DATASETS, RouteRequest, RoutingError, SourceMapping,
    SourcePolicy, SourceRouter,
)
from capital_observatory.ui import fill_table, local_time, make_table


STATUS = {"never": "не выполнялось", "running": "обновляется", "pending": "ожидает",
          "updated": "сохранено", "unchanged": "без новых данных", "success": "успешно",
          "partial": "частично", "error": "ошибка", "interrupted": "прервано"}


def moment(value):
    return local_time(datetime.fromisoformat(value)) if value else "нет"


def date_range(values, unknown=0):
    def display(value):
        return moment(value) if "T" in value else value
    label = "неизвестно" if not values else display(values[0])
    if len(values) > 1:
        label += " … " + display(values[-1]) + " (разные даты)"
    if unknown:
        label += f"; без даты: {unknown}"
    return label


class DataStatusPanel(QWidget):
    def __init__(self, catalog, parent=None, *, registry=None, clock=None):
        super().__init__(parent)
        self.catalog, self.registry, self.clock = catalog, registry, clock
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        controls = QHBoxLayout()
        self.read_button = QPushButton("Перечитать состояние из БД")
        self.read_button.clicked.connect(self.reload)
        controls.addWidget(self.read_button)
        self.edit_button = QPushButton("Настроить источники…")
        self.edit_button.clicked.connect(self.edit_sources)
        controls.addWidget(self.edit_button)
        controls.addStretch()
        layout.addLayout(controls)
        self.tabs = QTabWidget()
        self.datasets = make_table(["Инструмент / набор", "Охват", "Назначен / правило", "Фактический API / резерв",
            "Состояние / полнота", "Попытка", "Успех набора", "Проверка результата", "Даты наблюдений", "Допуск / диагностика"])
        self.providers = make_table(["Источник", "Допуск в реестре", "Очередь", "Пауза до", "Запросов всего", "HTTP", "Состояние очереди сохранено"])
        self.runs = make_table(["Запуск", "Причина", "Политика", "Начало", "Завершение", "Результат", "Lease до"])
        for table, name in ((self.datasets, "Наборы и охват"), (self.providers, "Источники и очередь"), (self.runs, "Последние 100 запусков")):
            table.setAccessibleName(name)
            for column in range(table.columnCount()):
                table.setColumnWidth(column, 240)
            self.tabs.addTab(table, name)
        layout.addWidget(self.tabs)
        note = QLabel("Чтение не запускает обновление. Число запросов накопительное по API, включая повторы. "
                      "Возраст проверки и дата рыночного наблюдения показаны отдельно; таймера обновлений нет.")
        note.setWordWrap(True)
        layout.addWidget(note)

    def reload(self):
        try:
            snapshot = DataStatus(self.catalog, self.registry, clock=self.clock).read()
        except (CatalogError, sqlite3.Error) as exc:
            self.summary.setText("Не удалось прочитать состояние; таблицы показывают предыдущий снимок: "
                                 + (str(exc) if isinstance(exc, CatalogError) else type(exc).__name__))
            return
        self.snapshot = snapshot
        state = snapshot["state"]
        self.summary.setText(
            f"{STATUS.get(state['last_status'], state['last_status'])} · Последнее успешное обновление: {moment(state['last_success_at'])}. "
            f"Попытка: {moment(state['last_attempt_at'])}. Обязательных наборов: {snapshot['scope_count']}; "
            f"охват v{snapshot['scope_version']}, политика v{snapshot['configuration_version']}. "
            f"Ожидают в активном запуске: {snapshot['pending_tasks']}. "
            f"Допуск при следующем запуске с: {moment(state['next_auto_due_at'])}.")
        names = {s["id"]: s["name"] for s in snapshot["sources"]}
        targets = {i.id: i.name for i in self.catalog.instruments()}
        targets.update({i.id: f"{i.symbol} · {i.venue}/{i.board}" for i in self.catalog.listings()})
        rows = []
        freshness = {"missing": "нет совместимых данных", "checked": "проверка моложе 24 ч", "stale_check": "проверка старше 24 ч"}
        for item in snapshot["datasets"]:
            request = item["request"]
            selected = names.get(item["selected_source_id"], "не назначен")
            rule = f"{item['policy_scope']} / {targets.get(item['policy_target'], item['policy_target'])}" if item["policy_scope"] else "нет правила"
            actual = names.get(item["actual_source_id"], "нет совместимого результата")
            if item["fallback_reason"]:
                actual += " · резерв: временная недоступность"
            detail = [x for x in (item["route_error"], item["error_code"], *item["warnings"]) if x]
            detail += [names.get(a["source_id"], a["source_id"]) + (": допуск подтверждён" if a["confirmed"] else ": допуск не подтверждён") for a in item["access"]]
            if item["reserve_source_ids"]:
                detail.append("Разрешённый резерв: " + " → ".join(names.get(s, s) for s in item["reserve_source_ids"]))
            rows.append((f"{targets.get(request['target'], request['target'])} / {request['dataset']}",
                "обязательный" if item["in_scope"] else "вне текущего охвата", f"{selected} · {rule}", actual,
                STATUS.get(item["last_status"], item["last_status"]) + " · " + freshness[item["freshness"]],
                moment(item["last_attempt_at"]), moment(item["last_success_at"]), moment(item["checked_at"]),
                date_range(item["observation_dates"], item["unknown_dates"]), "; ".join(detail)))
        fill_table(self.datasets, rows)
        fill_table(self.providers, [(p["name"], p["access_status"], "ЗАБЛОКИРОВАН" if p["blocked"] else "пауза" if p["paused"] else "нет активной паузы",
            moment(p["pause_until"]), p["requests_total"], p["last_http_status"], moment(p["updated_at"])) for p in snapshot["providers"]])
        fill_table(self.runs, [(r["id"], r["trigger"], r["configuration_version"], moment(r["started_at"]),
            moment(r["finished_at"]), STATUS.get(r["status"], r["status"]), moment(r["lease_until"]) if r["status"] == "running" else "—") for r in snapshot["runs"]])

    def edit_sources(self):
        dialog = SourceEditor(self.catalog, self, registry=self.registry)
        dialog.exec()
        self.reload()


class SourceEditor(QDialog):
    """Draft forms -> validated full preview -> one version with backup.

    Removal of an override restores inheritance; disabling explicitly blocks it.
    Neither action changes observations, access attestations or refresh scope.
    """
    def __init__(self, catalog, parent=None, *, registry=None):
        super().__init__(parent)
        self.catalog = catalog
        self.router = SourceRouter(catalog, registry)
        self.config = self.router.configuration()
        self.preview = None
        self.setWindowTitle("Источники данных · общий справочник")
        self.resize(960, 760)
        self.setMinimumSize(640, 520)
        outer = QVBoxLayout(self)
        note = QLabel("Назначения общие для портфелей. Приоритет: листинг → инструмент → тип. "
                      "Для цен нужны внешние ID каждого листинга. Допуск к API и охват обновлений настраиваются отдельно.")
        note.setWordWrap(True)
        outer.addWidget(note)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        sources = []
        for source in MarketStore(catalog).sources():
            if source.kind == "provider":
                try:
                    self.router.registry.get(source.code)
                    sources.append(source)
                except RoutingError:
                    pass
        self.source_names = {s.id: s.name for s in MarketStore(catalog).sources()}
        self.policy_table = make_table(["Область", "Цель", "Набор", "Основной → резерв", "Включено", "Условие резерва"])
        self.mapping_table = make_table(["Источник", "Набор", "Область", "Цель", "Внешний ID", "Рынок / режим", "Единица / валюта / смысл"])
        self.policy_table.cellClicked.connect(self.load_policy)
        self.mapping_table.cellClicked.connect(self.load_mapping)
        for table in (self.policy_table, self.mapping_table):
            table.setSortingEnabled(False)
            table.setMinimumHeight(130)
            for column in range(table.columnCount()):
                table.setColumnWidth(column, 180)
        self.policy_table.setColumnWidth(1, 260)
        self.mapping_table.setColumnWidth(3, 260)
        self.p_scope, self.p_target, self.p_dataset = QComboBox(), QComboBox(), QComboBox()
        self.p_scope.addItems(["listing", "instrument", "kind", "fx"])
        self.p_dataset.addItems(sorted(DATASETS))
        self.p_dataset.setCurrentText("latest")
        self.p_enabled = QCheckBox("Назначение включено")
        self.p_enabled.setChecked(True)
        self.p_fallback = QComboBox()
        self.p_fallback.addItem("Резерв запрещён", "never")
        self.p_fallback.addItem("При временной технической недоступности", "temporary_unavailable")
        self.p_source = QComboBox()
        self.p_sources = QListWidget()
        self.p_sources.setMaximumHeight(88)
        self.m_source, self.m_scope, self.m_target, self.m_dataset = (QComboBox() for _ in range(4))
        for source in sources:
            self.p_source.addItem(source.name, source.id)
            self.m_source.addItem(source.name, source.id)
        self.m_scope.addItems(["listing", "instrument", "fx"])
        self.m_dataset.addItems(sorted(DATASETS))
        self.m_dataset.setCurrentText("latest")
        self.m_fields = {name: QLineEdit() for name in ("external_id", "venue", "board", "market", "unit", "currency", "semantics")}
        policy_fields = [("Область правила", self.p_scope), ("Цель правила", self.p_target), ("Набор", self.p_dataset),
                         ("Состояние", self.p_enabled), ("Условие резерва", self.p_fallback), ("Источник", self.p_source),
                         ("Порядок: первый — основной", self.p_sources)]
        p_layout = self.form_tab("Назначения", self.policy_table, policy_fields)
        self.buttons(p_layout, [("Добавить в очередь источников", self.add_source), ("Убрать выбранный", self.remove_source), ("Выше", self.move_source)])
        self.buttons(p_layout, [("Внести правило в черновик", self.put_policy), ("Удалить правило / наследовать", self.remove_policy)])
        fields = [("Источник", self.m_source), ("Область mapping", self.m_scope), ("Цель mapping", self.m_target), ("Набор", self.m_dataset)]
        labels = ["Внешний ID", "Площадка", "Режим", "Рынок (shares/bonds)", "Единица", "Валюта (пусто для %)", "Смысл (snapshot/close)"]
        fields += list(zip(labels, self.m_fields.values()))
        m_layout = self.form_tab("Внешние идентификаторы", self.mapping_table, fields)
        self.buttons(m_layout, [("Внести mapping в черновик", self.put_mapping), ("Удалить mapping", self.remove_mapping)])
        self.preview_table = make_table(["Цель / набор", "Правило", "Основной → резерв / ошибка"])
        self.tabs.addTab(self.preview_table, "Предпросмотр маршрутов")
        self.message = QLabel()
        self.message.setWordWrap(True)
        outer.addWidget(self.message)
        actions = QHBoxLayout()
        self.preview_button = QPushButton("Проверить черновик")
        self.preview_button.clicked.connect(self.validate_draft)
        actions.addWidget(self.preview_button)
        self.apply_button = QPushButton("Сохранить версию с backup")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self.apply_draft)
        actions.addWidget(self.apply_button)
        reset = QPushButton("Сбросить черновик")
        reset.clicked.connect(self.reset_draft)
        actions.addWidget(reset)
        close = QPushButton("Закрыть")
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        outer.addLayout(actions)
        self.p_scope.currentTextChanged.connect(lambda: self.populate_targets(self.p_scope, self.p_target))
        self.m_scope.currentTextChanged.connect(lambda: self.populate_targets(self.m_scope, self.m_target))
        self.m_target.currentIndexChanged.connect(self.prefill_listing)
        self.populate_targets(self.p_scope, self.p_target)
        self.populate_targets(self.m_scope, self.m_target)
        # Any edited form invalidates the preview, including edits not staged.
        for widget in (self.p_scope, self.p_target, self.p_dataset, self.p_source, self.p_fallback,
                       self.m_scope, self.m_target, self.m_dataset, self.m_source):
            widget.currentTextChanged.connect(self.invalidate)
        self.p_enabled.toggled.connect(self.invalidate)
        for widget in self.m_fields.values():
            widget.textChanged.connect(self.invalidate)
        self.draw_draft()

    def form_tab(self, title, table, fields):
        content = QWidget()
        layout = QVBoxLayout(content)
        table.setAccessibleName(title)
        layout.addWidget(table)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        for label, widget in fields:
            widget.setAccessibleName(label)
            if isinstance(widget, QComboBox):
                widget.setMinimumContentsLength(16)
                widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            form.addRow(label, widget)
        layout.addLayout(form)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, title)
        return layout

    @staticmethod
    def buttons(layout, actions):
        row = QHBoxLayout()
        for label, callback in actions:
            button = QPushButton(label)
            button.clicked.connect(callback)
            row.addWidget(button)
        layout.addLayout(row)

    def populate_targets(self, scope, target):
        target.clear()
        target.setEditable(scope.currentText() == "fx")
        if scope.currentText() == "listing":
            for item in self.catalog.listings():
                target.addItem(f"{item.symbol} · {item.venue}/{item.board}", item.id)
        elif scope.currentText() == "instrument":
            for item in self.catalog.instruments():
                target.addItem(item.name, item.id)
        elif scope.currentText() == "kind":
            for kind in sorted(KINDS):
                target.addItem(kind, kind)
        else:
            target.setEditText("")

    @staticmethod
    def target_value(widget):
        return widget.currentText().strip() if widget.isEditable() else widget.currentData()

    @staticmethod
    def select_target(widget, value):
        if widget.isEditable():
            widget.setEditText(value)
        else:
            widget.setCurrentIndex(widget.findData(value))

    def prefill_listing(self):
        if self.m_scope.currentText() != "listing":
            return
        listing = next((i for i in self.catalog.listings() if i.id == self.m_target.currentData()), None)
        if listing:
            for key, value in (("external_id", listing.symbol), ("venue", listing.venue), ("board", listing.board)):
                self.m_fields[key].setText(value)

    def invalidate(self, *_):
        self.preview = None
        self.apply_button.setEnabled(False)
        self.message.setText("Черновик изменён. Внесите поля в черновик и проверьте его перед сохранением.")

    def reset_draft(self):
        self.config = self.router.configuration()
        self.draw_draft()
        self.p_sources.clear()
        for widget in self.m_fields.values():
            widget.clear()
        self.prefill_listing()
        self.message.setText(f"Прочитана версия {self.config.base_version}; несохранённый черновик сброшен.")

    def add_source(self):
        from PySide6.QtWidgets import QListWidgetItem
        source_id = self.p_source.currentData()
        if source_id and source_id not in [self.p_sources.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.p_sources.count())]:
            item = QListWidgetItem(self.p_source.currentText())
            item.setData(Qt.ItemDataRole.UserRole, source_id)
            self.p_sources.addItem(item)
            self.invalidate()

    def remove_source(self):
        self.p_sources.takeItem(self.p_sources.currentRow())
        self.invalidate()

    def move_source(self):
        row = self.p_sources.currentRow()
        if row > 0:
            item = self.p_sources.takeItem(row)
            self.p_sources.insertItem(row - 1, item)
            self.p_sources.setCurrentRow(row - 1)
            self.invalidate()

    def policy_key(self):
        return self.p_scope.currentText(), self.target_value(self.p_target), self.p_dataset.currentText()

    def put_policy(self):
        key = self.policy_key()
        sources = tuple(self.p_sources.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.p_sources.count()))
        policy = SourcePolicy(*key, sources, self.p_enabled.isChecked(), self.p_fallback.currentData())
        self.config = replace(self.config, policies=tuple(p for p in self.config.policies if (p.scope, p.target, p.dataset) != key) + (policy,))
        self.draw_draft()

    def remove_policy(self):
        self.config = replace(self.config, policies=tuple(p for p in self.config.policies if (p.scope, p.target, p.dataset) != self.policy_key()))
        self.draw_draft()

    def mapping_key(self):
        return self.m_source.currentData(), self.m_dataset.currentText(), self.m_scope.currentText(), self.target_value(self.m_target)

    def put_mapping(self):
        mapping = SourceMapping(*self.mapping_key(), **{key: w.text().strip() for key, w in self.m_fields.items()})
        self.config = replace(self.config, mappings=tuple(m for m in self.config.mappings if (m.source_id, m.dataset, m.scope, m.target) != self.mapping_key()) + (mapping,))
        self.draw_draft()

    def remove_mapping(self):
        self.config = replace(self.config, mappings=tuple(m for m in self.config.mappings if (m.source_id, m.dataset, m.scope, m.target) != self.mapping_key()))
        self.draw_draft()

    def draw_draft(self):
        self.invalidate()
        fill_table(self.policy_table, [(p.scope, p.target, p.dataset, " → ".join(self.source_names.get(s, s) for s in p.sources),
            "да" if p.enabled else "нет", p.fallback_on) for p in self.config.policies], sortable=False)
        fill_table(self.mapping_table, [(self.source_names.get(m.source_id, m.source_id), m.dataset, m.scope, m.target,
            m.external_id, f"{m.market}/{m.board}", f"{m.unit}/{m.currency}/{m.semantics}") for m in self.config.mappings], sortable=False)
        # Row indices identify immutable draft entries; do not sort these forms.
        self.policy_table.setSortingEnabled(False)
        self.mapping_table.setSortingEnabled(False)

    def load_policy(self, row, _column=0):
        from PySide6.QtWidgets import QListWidgetItem
        policy = self.config.policies[row]
        self.p_scope.setCurrentText(policy.scope)
        self.select_target(self.p_target, policy.target)
        self.p_dataset.setCurrentText(policy.dataset)
        self.p_enabled.setChecked(policy.enabled)
        self.p_fallback.setCurrentIndex(self.p_fallback.findData(policy.fallback_on))
        self.p_sources.clear()
        for source in policy.sources:
            item = QListWidgetItem(self.source_names.get(source, source))
            item.setData(Qt.ItemDataRole.UserRole, source)
            self.p_sources.addItem(item)
        self.invalidate()

    def load_mapping(self, row, _column=0):
        mapping = self.config.mappings[row]
        self.m_source.setCurrentIndex(self.m_source.findData(mapping.source_id))
        self.m_scope.setCurrentText(mapping.scope)
        self.select_target(self.m_target, mapping.target)
        self.m_dataset.setCurrentText(mapping.dataset)
        for key, widget in self.m_fields.items():
            widget.setText(getattr(mapping, key))
        self.invalidate()

    def validate_draft(self):
        self.invalidate()
        try:
            self.preview = self.router.preview(self.config)
            requests = {RouteRequest(m.scope, m.target, m.dataset, m.unit, m.currency, m.semantics) for m in self.config.mappings}
            if self.catalog.schema_version >= 6:
                from capital_observatory.refresh import RefreshSettings
                requests.update(RefreshSettings(self.catalog).scope()[1])
            rows = []
            for request in sorted(requests, key=lambda r: (r.target, r.dataset, r.unit, r.currency, r.semantics)):
                try:
                    plan = self.router._resolve(request, self.config)
                    rows.append((f"{request.target}/{request.dataset}", f"{plan.policy_scope}/{plan.policy_target}",
                                 " → ".join(self.source_names.get(c.source_id, c.source_id) for c in plan.candidates)))
                except RoutingError as exc:
                    rows.append((f"{request.target}/{request.dataset}", "неполно", str(exc)))
            fill_table(self.preview_table, rows)
            self.tabs.setCurrentWidget(self.preview_table)
            self.message.setText(f"Будет создана версия {self.config.base_version + 1}: mapping {len(self.config.mappings)}, "
                f"правил {len(self.config.policies)}. Неполные маршруты не разрешают загрузку. " + "; ".join(self.preview.warnings))
            self.apply_button.setEnabled(True)
        except (CatalogError, sqlite3.Error) as exc:
            self.preview = None
            self.message.setText("Не сохранено: " + (str(exc) if isinstance(exc, CatalogError) else type(exc).__name__))

    def apply_draft(self):
        if self.preview is None:
            return
        try:
            version, backup = self.router.apply(self.preview)
            self.config = self.router.configuration()
            self.draw_draft()
            self.message.setText(f"Сохранена версия {version}. Backup: {backup}. Обновление рынка не запускалось.")
        except (CatalogError, sqlite3.Error) as exc:
            self.invalidate()
            self.message.setText("Не сохранено: " + (str(exc) if isinstance(exc, CatalogError) else type(exc).__name__))
