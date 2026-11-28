# Реализованная модель данных

На 28.11.2026 реализован только MD-01. Все перечисленные таблицы общие и не имеют `portfolio_id`.

| Таблица | Ключи и содержимое |
|---|---|
| `instrument` | PK `id` UUID; `name`; `kind`; nullable UNIQUE `isin`; nullable `face_currency`; `status` |
| `trading_listing` | PK `id` UUID; FK `instrument_id` RESTRICT; UNIQUE `(venue, board, symbol)`; nullable `trading_currency`, `settlement_currency`, `lot_size` |
| `external_identifier` | PK `(namespace, value)`; FK `instrument_id` RESTRICT; nullable `source_sha256` первого переноса |

`instrument` 1:N `trading_listing` и 1:N `external_identifier`. FK включены на каждом соединении. Имена и типы валидируются application API. ISIN дополнительно проверяется по контрольной цифре. Лоты хранятся в TEXT, возвращаются Decimal; финансовых SQL-агрегаций нет. Отсутствие значения — SQL NULL, неизвестный тип/статус — явный `unknown`.

Инициализация v0→v1 выполняется одной транзакцией под write lock; повторная инициализация v1 сохраняет данные. Неизвестные версии и чужие непустые БД отвергаются. `PRAGMA user_version=1` фиксирует baseline; код схемы находится в `capital_observatory/catalog.py`. Миграции рыночного хранилища появятся в MD-02.

Импорт — добавление справочника и соответствий, без скрытого редактирования имеющихся фактов. Исправления и историчность меняющихся рыночных метаданных требуют отдельного use case; до него конфликтующий лот/валюта/ISIN блокирует импорт всей партии. `source_sha256` не является ключом идемпотентности: им служит стабильное соответствие namespace/value. При переименовании тикера нужен явный алиас или достоверный ISIN.

Не реализованы таблицы источников рынка, котировок, истории, FX, sync, счетов, портфелей и ledger. Банковские и внебиржевые инструменты могут существовать без TradingListing; для них не создаётся вымышленная биржевая цена.

Подробности идентичности, ограничений и переноса: [ADR 0004](adr/0004-catalog-identity-and-import.md).
