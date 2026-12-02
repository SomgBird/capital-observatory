"""Read-only transitional positions, explicit mapping, local valuation and plan."""
from decimal import Decimal, InvalidOperation
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QScrollArea, QTabWidget, QVBoxLayout, QWidget,
)

from capital_observatory.catalog import CatalogError
from capital_observatory.portfolio_view import (
    PortfolioMarketService, PositionBinding, load_positions, plan_purchases, weight, target_weight,
)
from capital_observatory.ui import fill_table, make_table


def amount(value):
    if value is None:
        return '—'
    text = format(value, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def number(text, label):
    try:
        return Decimal(text)
    except InvalidOperation:
        raise CatalogError('Введите число: ' + label) from None


def fill_values(table, rows, columns):
    fill_table(table, rows, sortable=False)
    for row in range(table.rowCount()):
        for column in columns:
            table.item(row, column).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


class PortfolioPanel(QWidget):
    def __init__(self, catalog, parent=None, *, registry=None, clock=None):
        super().__init__(parent)
        self.catalog = catalog
        self.service = PortfolioMarketService(catalog, registry, clock=clock)
        self.data = self.snapshot = self.plan = None
        self.mapping_widgets = []
        layout = QVBoxLayout(self)
        note = QLabel('Переходный файл вне портфелей · только чтение. Счета, деньги и себестоимость не подтверждены. '
                      'Файл задаёт лоты и цели; цены и FX читаются только из локальной БД.')
        note.setWordWrap(True)
        layout.addWidget(note)
        controls = QHBoxLayout()
        self.open_button = QPushButton('Открыть позиции JSON / XLSX…')
        self.open_button.clicked.connect(self.choose_file)
        self.read_button = QPushButton('Оценить по данным БД')
        self.read_button.clicked.connect(self.evaluate)
        self.read_button.setEnabled(False)
        controls.addWidget(self.open_button)
        controls.addWidget(self.read_button)
        layout.addLayout(controls)
        self.summary = QLabel('Нет данных: откройте файл и явно сопоставьте каждую позицию с листингом.')
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.mapping = make_table(['Позиция / класс', 'Листинг каталога', 'Бумаг в исходном лоте', 'Читать локальные данные'])
        for i, width in enumerate((230, 330, 180, 260)):
            self.mapping.setColumnWidth(i, width)
        self.mapping.setAccessibleName('Явное сопоставление переходных позиций')
        self.tabs.addTab(self.mapping, 'Сопоставление')
        self.positions = make_table(['Позиция', 'Лоты', 'Бумаги', 'Стоимость, RUB', 'Доля, %', 'Цель, %',
                                     'Назначен / фактический источник', 'Предупреждения / неполнота'])
        self.tabs.addTab(self.positions, 'Позиции')
        self.evidence = make_table(['Позиция', 'Поле / пара', 'Значение', 'Единица / валюта',
                                   'Дата наблюдения', 'Получено', 'Качество', 'Источник / политика / запуск'])
        self.tabs.addTab(self.evidence, 'Исходные данные')
        self.purchases = make_table(['Позиция', 'Купить лотов', 'До, RUB', 'После, RUB',
                                    'Доля до, %', 'Доля после, %', 'Цель, %'])
        self.tabs.addTab(self.purchases, 'Сценарий покупок')
        for table in (self.positions, self.evidence, self.purchases):
            for i in range(table.columnCount()):
                table.setColumnWidth(i, 160 if i < 6 else 360)
        self.purchases.setColumnWidth(6, 160)
        fx_row = QHBoxLayout()
        fx_row.addWidget(QLabel('FX'))
        self.fx_source = QComboBox()
        self.fx_source.setAccessibleName('Локальный источник FX')
        self.fx_source.addItem('По текущей политике', None)
        for source in self.service.store.sources():
            self.fx_source.addItem('Локальный кэш: ' + source.name, source.id)
        self.fx_source.currentIndexChanged.connect(self.invalidate)
        fx_row.addWidget(self.fx_source, 1)
        layout.addLayout(fx_row)
        budget_row = QHBoxLayout()
        budget_row.addWidget(QLabel('Бюджет сценария, RUB'))
        self.budget = QLineEdit()
        self.budget.setAccessibleName('Бюджет сценария покупок в рублях')
        self.budget.setPlaceholderText('Введите сумму; это не остаток денег')
        self.budget.textChanged.connect(self.clear_plan)
        budget_row.addWidget(self.budget, 1)
        self.plan_button = QPushButton('Рассчитать покупки')
        self.plan_button.setEnabled(False)
        self.plan_button.clicked.connect(self.calculate_plan)
        budget_row.addWidget(self.plan_button)
        layout.addLayout(budget_row)
        self.acknowledge = QCheckBox('Использовать этот снимок с указанными предупреждениями')
        self.acknowledge.toggled.connect(self.clear_plan)
        layout.addWidget(self.acknowledge)
        self.message = QLabel('Рекомендации не меняют позиции. Комиссии, резерв, налоги и ограничения счетов пока не учтены.')
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        messages = QScrollArea()
        messages.setWidgetResizable(True)
        messages.setWidget(self.message)
        messages.setMinimumHeight(64)
        messages.setMaximumHeight(140)
        layout.addWidget(messages)

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Открыть позиции только для чтения', '', 'Позиции (*.json *.xlsx)')
        if path:
            self.load_file(path)

    def load_file(self, path):
        # Failed load clears the old session so a previous plan cannot appear
        # to belong to a new/malformed file.
        self.invalidate()
        self.data = None
        self.mapping.setRowCount(0)
        self.mapping_widgets = []
        self.read_button.setEnabled(False)
        self.budget.clear()
        try:
            data = load_positions(path)
            self.set_positions(data)
        except (ValueError, ArithmeticError, OSError, BadZipFile, ParseError, KeyError) as exc:
            self.summary.setText('Не удалось открыть позиции: ' + str(exc))

    def set_positions(self, data):
        from capital_observatory.legacy.storage import validate
        validate(data)
        self.invalidate()
        self.data = data
        self.fx_source.clear()
        self.fx_source.addItem('По текущей политике', None)
        for item in self.service.store.sources():
            self.fx_source.addItem('Локальный кэш: ' + item.name, item.id)
        self.mapping_widgets = []
        fill_table(self.mapping, [(a['ticker'] + ' · ' + a['group'], '', '', '') for a in data['assets']], sortable=False)
        names = {i.id: i.name for i in self.catalog.instruments()}
        for index, asset in enumerate(data['assets']):
            listing, source, lot = QComboBox(), QComboBox(), QLineEdit()
            listing.setAccessibleName('Листинг позиции ' + asset['ticker'])
            source.setAccessibleName('Источник позиции ' + asset['ticker'])
            lot.setAccessibleName('Исходный размер лота ' + asset['ticker'])
            listing.addItem('Выберите явно…', None)
            for item in self.catalog.listings():
                listing.addItem(f'{item.symbol} · {item.venue}/{item.board} · {names[item.instrument_id]} · {item.id}', item.id)
            source.addItem('По текущей политике', None)
            for item in self.service.store.sources():
                source.addItem('Локальный кэш: ' + item.name, item.id)
            lot.setPlaceholderText('Подтвердите исходный лот')
            listing.currentIndexChanged.connect(self.invalidate)
            source.currentIndexChanged.connect(self.invalidate)
            lot.textChanged.connect(self.invalidate)
            self.mapping.setCellWidget(index, 1, listing)
            self.mapping.setCellWidget(index, 2, lot)
            self.mapping.setCellWidget(index, 3, source)
            self.mapping_widgets.append((listing, lot, source))
        self.budget.setText(amount(data['deposit']) if 'deposit' in data else '')
        self.summary.setText(f'Позиции: {len(data["assets"])}. Подтвердите листинги и исходные размеры лотов. Цены файла не используются.')
        self.read_button.setEnabled(True)
        self.tabs.setCurrentWidget(self.mapping)

    def clear_plan(self, *_):
        self.plan = None
        self.purchases.setRowCount(0)
        self.message.setText('Сценарий не рассчитан. Комиссии, резерв, налоги и ограничения счетов не учтены.')

    def invalidate(self, *_):
        self.snapshot = None
        self.plan_button.setEnabled(False)
        self.acknowledge.setChecked(False)
        self.clear_plan()
        self.positions.setRowCount(0)
        self.evidence.setRowCount(0)
        if self.data is not None:
            self.summary.setText('Параметры изменены; повторите оценку по данным БД.')

    def evaluate(self):
        self.invalidate()
        if self.data is None:
            return
        try:
            bindings = [PositionBinding(a['ticker'], listing.currentData(), number(lot.text(), 'исходный размер лота'), source.currentData())
                        for a, (listing, lot, source) in zip(self.data['assets'], self.mapping_widgets)
                        if listing.currentData() is not None]
            fx_id = self.fx_source.currentData()
            fx_sources = ({row.fx.base_currency: fx_id for row in self.service.store.fx_rates()} if fx_id else {})
            self.snapshot = self.service.read(self.data, bindings, fx_sources=fx_sources)
            snapshot = self.snapshot
            groups = dict(snapshot.groups)
            sources = {s.id: s.name for s in self.service.store.sources()}
            rows, evidence = [], []
            for p in snapshot.positions:
                rows.append((p.ticker, p.lots, amount(p.quantity), amount(p.value),
                             amount(weight(p.value, snapshot.known_value)) if snapshot.complete else None,
                             amount(target_weight(groups[p.group], p.target)),
                             f'{sources.get(p.selected_source_id, "—")} / {sources.get(p.actual_source_id, "—")}',
                             '; '.join((*p.warnings, *p.blockers))))
                for entry in p.evidence:
                    fact = dict(entry)
                    evidence.append((p.ticker, fact.get('field', 'FX ' + fact.get('base_currency', '') + '/RUB'),
                                     fact.get('value', fact.get('rate')), fact.get('unit', 'quote_per_base') + ' / ' + str(fact.get('currency', 'RUB')),
                                     fact.get('observed_at') or fact.get('market_date') or fact.get('rate_date') or 'неизвестно',
                                     fact.get('retrieved_at'), fact.get('quality'),
                                     f'{sources.get(fact.get("source_id", p.actual_source_id), "—")} / '
                                     f'{fact.get("policy_version", p.policy_version)} / {fact.get("run_id", p.run_id)}'))
            fill_values(self.positions, rows, range(1, 6))
            fill_values(self.evidence, evidence, (2,))
            state = 'Стоимость позиций' if snapshot.complete else 'Известная часть стоимости · оценка неполная'
            if not any(p.value is not None for p in snapshot.positions):
                text = 'Нет данных для оценки; стоимость неизвестна'
            else:
                text = f'{state}: {amount(snapshot.known_value)} RUB'
            self.summary.setText(text + ' · без денежных остатков. Даты и качество — в исходных данных.')
            self.message.setText('\n'.join((*snapshot.blockers, *snapshot.warnings)) or 'Снимок готов. Бюджет задаётся отдельно.')
            self.plan_button.setEnabled(not snapshot.blockers)
            self.tabs.setCurrentWidget(self.positions)
        except (ValueError, ArithmeticError) as exc:
            self.message.setText('Оценка недоступна: ' + str(exc))

    def calculate_plan(self):
        self.clear_plan()
        if self.snapshot is None:
            return
        try:
            self.plan = plan_purchases(self.snapshot, number(self.budget.text(), 'бюджет сценария'),
                                       acknowledge_warnings=self.acknowledge.isChecked())
            plan = self.plan
            fill_values(self.purchases, [(p.ticker, n, amount(before), amount(after), amount(w1), amount(w2), amount(target))
                       for p, n, before, after, w1, w2, target in zip(self.snapshot.positions, plan.counts,
                       plan.before_values, plan.after_values, plan.before_weights, plan.after_weights, plan.target_weights)], range(1, 7))
            self.message.setText(f'Остаток бюджета: {amount(plan.remaining)} RUB · снимок {plan.valued_at.isoformat()}\n'
                                 + '\n'.join(plan.warnings))
            self.tabs.setCurrentWidget(self.purchases)
        except (ValueError, ArithmeticError) as exc:
            self.message.setText('Расчёт недоступен: ' + str(exc))
