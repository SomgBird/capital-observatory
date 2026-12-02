"""PF-01 directory forms; no positions, valuation or market refresh actions."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QTabWidget, QVBoxLayout, QWidget,
)
import sqlite3

from capital_observatory.catalog import CatalogError
from capital_observatory.portfolios import PortfolioDirectory, select_context
from capital_observatory.ui import fill_table, make_table


KINDS = {'real': 'Реальный', 'virtual': 'Виртуальный'}
STATUSES = {'active': 'Активен', 'archived': 'Архив'}
ACCOUNT_TYPES = {'broker': 'Брокерский', 'iis': 'ИИС', 'bank': 'Банковский', 'cash': 'Денежный', 'virtual': 'Виртуальный'}


class DirectoryEditor(QDialog):
    saved = Signal()

    def __init__(self, directory, entity, item=None, parent=None):
        super().__init__(parent)
        self.directory, self.entity, self.item = directory, entity, item
        self.fields = {}
        self.setWindowTitle(('Изменить ' if item else 'Создать ') + ('портфель' if entity == 'portfolio' else 'счёт'))
        self.resize(600, 680)
        self.setMinimumSize(420, 420)
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        form = QFormLayout(body)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        scroll.setWidget(body)
        layout.addWidget(scroll)
        specs = [('name', 'Название', None), ('description', 'Описание', 'multiline')]
        if entity == 'portfolio':
            specs += [('kind', 'Тип', KINDS), ('base_currency', 'Валюта учёта', None),
                      ('horizon_date', 'Горизонт YYYY-MM-DD (необязательно)', None),
                      ('goal', 'Цель (описание)', 'multiline'), ('benchmark', 'Бенчмарк (название)', None),
                      ('risk_level', 'Уровень риска (заметка)', None)]
        else:
            types = ACCOUNT_TYPES
            if item:
                types = {k: v for k, v in types.items() if (k == 'virtual') == (item.account_type == 'virtual')}
            specs += [('account_type', 'Тип счёта', types), ('institution', 'Организация', None),
                      ('restrictions', 'Ограничения (описание)', 'multiline')]
        specs += [('status', 'Статус', STATUSES), ('notes', 'Заметки', 'multiline')]
        for key, label, variant in specs:
            value = getattr(item, key) if item else {'base_currency': 'RUB'}.get(key, '')
            if isinstance(variant, dict):
                widget = QComboBox()
                for code, title in variant.items():
                    widget.addItem(title, code)
                if item:
                    widget.setCurrentIndex(widget.findData(value))
            elif variant == 'multiline':
                widget = QPlainTextEdit()
                widget.setPlainText(value or '')
                widget.setMaximumHeight(76)
            else:
                widget = QLineEdit(value or '')
                widget.setMaxLength(200)
            widget.setObjectName(key)
            widget.setAccessibleName(label)
            if item and key in {'kind', 'base_currency'}:
                widget.setEnabled(False)
                widget.setToolTip('Тип real/virtual и валюта портфеля сохраняются для всей истории')
            self.fields[key] = widget
            form.addRow(label, widget)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText('Сохранить')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Отмена')
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        data = {}
        for key, widget in self.fields.items():
            if self.item and key in {'kind', 'base_currency'}:
                continue
            value = (widget.currentData() if isinstance(widget, QComboBox) else
                     widget.toPlainText() if isinstance(widget, QPlainTextEdit) else widget.text())
            data[key] = (value or None) if key == 'horizon_date' else value
        try:
            if self.item:
                getattr(self.directory, 'update_' + self.entity)(self.item.id, self.item.revision, **data)
            else:
                getattr(self.directory, 'create_' + self.entity)(**data)
        except (CatalogError, sqlite3.Error) as exc:
            self.error.setText(str(exc))
            return
        self.saved.emit()
        self.accept()


class DirectoryPanel(QWidget):
    changed = Signal()

    def __init__(self, catalog, parent=None):
        super().__init__(parent)
        self.directory = PortfolioDirectory(catalog)
        self.context_id = None
        self.editor = None
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.portfolios = make_table(['Название', 'Тип', 'Статус', 'Валюта', 'Горизонт', 'Цель', 'UUID'])
        self.accounts = make_table(['Название', 'Тип счёта', 'Статус', 'Организация', 'Ограничения (описание)', 'UUID'])
        for entity, table, title in (('portfolio', self.portfolios, 'Портфели · все типы'),
                                     ('account', self.accounts, 'Счета · все типы')):
            page = QWidget()
            body = QVBoxLayout(page)
            body.addWidget(table, 1)
            controls = QHBoxLayout()
            for label, action in (('Создать…', lambda _, e=entity: self.open_editor(e)),
                                  ('Изменить…', lambda _, e=entity: self.open_selected(e)),
                                  ('Архив / восстановить', lambda _, e=entity: self.archive(e)),
                                  ('Удалить…', lambda _, e=entity: self.delete(e))):
                button = QPushButton(label)
                button.clicked.connect(action)
                controls.addWidget(button)
            body.addLayout(controls)
            self.tabs.addTab(page, title)
            for i in range(table.columnCount()):
                table.setColumnWidth(i, 170 if i < 4 else 280)
            table.setAccessibleName(title)
        links = QWidget()
        links_layout = QVBoxLayout(links)
        self.links = make_table(['Портфель', 'Счёт', 'Тип', 'Статус портфеля / счёта', 'Связаны с'])
        for i in range(5):
            self.links.setColumnWidth(i, 230)
        links_layout.addWidget(self.links, 1)
        note = QLabel('Связи показаны для выбранного контекста. Один счёт может обслуживать несколько портфелей. '
                      'Связь сама по себе не распределяет позиции и деньги.')
        note.setWordWrap(True)
        links_layout.addWidget(note)
        self.link_portfolio, self.link_account = QComboBox(), QComboBox()
        for combo in (self.link_portfolio, self.link_account):
            combo.setMinimumContentsLength(15)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.link_portfolio.setAccessibleName('Портфель новой связи')
        self.link_account.setAccessibleName('Счёт новой связи')
        self.link_portfolio.currentIndexChanged.connect(self.populate_link_accounts)
        controls = QFormLayout()
        controls.addRow('Портфель', self.link_portfolio)
        controls.addRow('Счёт', self.link_account)
        links_layout.addLayout(controls)
        buttons = QHBoxLayout()
        link_button, unlink_button = QPushButton('Связать'), QPushButton('Убрать выбранную связь')
        link_button.clicked.connect(self.link)
        unlink_button.clicked.connect(self.unlink)
        buttons.addWidget(link_button)
        buttons.addWidget(unlink_button)
        links_layout.addLayout(buttons)
        self.tabs.addTab(links, 'Связи контекста')
        self.message = QLabel('Учёт стоимости и остатков появится после журнала операций. Здесь управляются только справочники.')
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        reload_button = QPushButton('Перечитать справочники из БД')
        reload_button.clicked.connect(lambda: self.changed.emit())
        layout.addWidget(reload_button)
        self.reload()

    def set_context(self, identity):
        self.context_id = identity
        self.reload()

    def reload(self):
        directory = self.directory
        snapshot = directory.read()
        portfolios, accounts = snapshot.portfolios, snapshot.accounts
        fill_table(self.portfolios, [(p.name, KINDS[p.kind], STATUSES[p.status], p.base_currency,
                   p.horizon_date, p.goal, p.id) for p in portfolios], sortable=False)
        fill_table(self.accounts, [(a.name, ACCOUNT_TYPES[a.account_type], STATUSES[a.status],
                   a.institution, a.restrictions, a.id) for a in accounts], sortable=False)
        for table, items in ((self.portfolios, portfolios), (self.accounts, accounts)):
            for row, item in enumerate(items):
                table.item(row, 0).setData(Qt.ItemDataRole.UserRole, item.id)
        if self.context_id is not None and self.context_id not in {p.id for p in portfolios}:
            self.context_id = None
        context = select_context(snapshot, self.context_id)
        if context.portfolio_id is None:
            summary = f'Все реальные портфели: {len(context.portfolios)} · реальных счетов: {len(context.accounts)}. Виртуальные исключены.'
        else:
            p = context.portfolios[0]
            summary = f'{KINDS[p.kind]} портфель «{p.name}» · {STATUSES[p.status]} · {p.base_currency} · связанных счетов: {len(context.accounts)}.'
        self.summary.setText(summary + ' Стоимость и остатки пока неизвестны: журнал операций не подключён.')
        pmap, amap = {p.id: p for p in portfolios}, {a.id: a for a in accounts}
        fill_table(self.links, [(pmap[l.portfolio_id].name, amap[l.account_id].name, KINDS[pmap[l.portfolio_id].kind],
                   STATUSES[pmap[l.portfolio_id].status] + ' / ' + STATUSES[amap[l.account_id].status], l.created_at)
                   for l in context.links], sortable=False)
        for row, link in enumerate(context.links):
            self.links.item(row, 0).setData(Qt.ItemDataRole.UserRole, (link.portfolio_id, link.account_id))
        previous = self.link_portfolio.currentData()
        self.link_portfolio.blockSignals(True)
        self.link_portfolio.clear()
        for p in portfolios:
            if p.status == 'active':
                self.link_portfolio.addItem(f'{p.name} · {KINDS[p.kind]} · {p.id[:8]}', p.id)
        selected = self.link_portfolio.findData(self.context_id or previous)
        if selected >= 0:
            self.link_portfolio.setCurrentIndex(selected)
        self.link_portfolio.blockSignals(False)
        self.populate_link_accounts()

    def populate_link_accounts(self, *_):
        identity = self.link_portfolio.currentData()
        previous = self.link_account.currentData()
        self.link_account.clear()
        if identity is None:
            return
        try:
            p = self.directory.portfolio(identity)
            for account in self.directory.accounts():
                if account.status == 'active' and (account.account_type == 'virtual') == (p.kind == 'virtual'):
                    self.link_account.addItem(f'{account.name} · {ACCOUNT_TYPES[account.account_type]} · {account.id[:8]}', account.id)
            index = self.link_account.findData(previous)
            if index >= 0:
                self.link_account.setCurrentIndex(index)
        except CatalogError as exc:
            self.message.setText(str(exc))

    def selected(self, table):
        rows = table.selectionModel().selectedRows()
        if not rows:
            raise CatalogError('Выберите строку таблицы')
        return table.item(rows[0].row(), 0).data(Qt.ItemDataRole.UserRole)

    def open_editor(self, entity, item=None):
        self.editor = DirectoryEditor(self.directory, entity, item, self)
        self.editor.saved.connect(self.changed.emit)
        self.editor.setWindowModality(Qt.WindowModality.WindowModal)
        self.editor.open()

    def open_selected(self, entity):
        try:
            identity = self.selected(self.portfolios if entity == 'portfolio' else self.accounts)
            self.open_editor(entity, getattr(self.directory, entity)(identity))
        except CatalogError as exc:
            self.message.setText(str(exc))

    def archive(self, entity):
        try:
            identity = self.selected(self.portfolios if entity == 'portfolio' else self.accounts)
            item = getattr(self.directory, entity)(identity)
            getattr(self.directory, 'update_' + entity)(item.id, item.revision,
                status='archived' if item.status == 'active' else 'active')
            self.changed.emit()
        except (CatalogError, sqlite3.Error) as exc:
            self.message.setText(str(exc))

    def delete(self, entity):
        try:
            identity = self.selected(self.portfolios if entity == 'portfolio' else self.accounts)
            item = getattr(self.directory, entity)(identity)
            if QMessageBox.question(self, 'Удаление записи', f'Удалить «{item.name}»? Связанные записи удалить нельзя.',
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            getattr(self.directory, 'delete_' + entity)(item.id, item.revision)
            self.changed.emit()
        except (CatalogError, sqlite3.Error) as exc:
            self.message.setText(str(exc))

    def link(self):
        try:
            if not self.link_portfolio.currentData() or not self.link_account.currentData():
                raise CatalogError('Выберите активные портфель и совместимый счёт')
            changed = self.directory.link(self.link_portfolio.currentData(), self.link_account.currentData())
            self.changed.emit()
            self.message.setText('Связь создана; позиции и деньги не распределялись.' if changed else 'Связь уже существует.')
        except (CatalogError, sqlite3.Error) as exc:
            self.message.setText(str(exc))

    def unlink(self):
        try:
            self.directory.unlink(*self.selected(self.links))
            self.changed.emit()
            self.message.setText('Связь удалена. Финансовые операции не изменялись.')
        except (CatalogError, sqlite3.Error) as exc:
            self.message.setText(str(exc))
