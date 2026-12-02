# Реализованная модель данных

На 02.12.2026 реализованы MD-01, локальное хранилище MD-02 и базовая конфигурация MD-09 (схема v3). Все перечисленные таблицы общие и не имеют `portfolio_id`.

| Таблица | Ключи и содержимое |
|---|---|
| `instrument` | PK `id` UUID; `name`; `kind`; nullable UNIQUE `isin`; nullable `face_currency`; `status` |
| `trading_listing` | PK `id` UUID; FK `instrument_id` RESTRICT; UNIQUE `(venue, board, symbol)`; nullable `trading_currency`, `settlement_currency`, `lot_size` |
| `external_identifier` | PK `(namespace, value)`; FK `instrument_id` RESTRICT; nullable `source_sha256` первого переноса |

`instrument` 1:N `trading_listing` и 1:N `external_identifier`. FK включены на каждом соединении. Имена и типы валидируются application API. ISIN дополнительно проверяется по контрольной цифре. Лоты хранятся в TEXT, возвращаются Decimal; финансовых SQL-агрегаций нет. Отсутствие значения — SQL NULL, неизвестный тип/статус — явный `unknown`.

MD-01 v1 остаётся поддерживаемым для чтения каталога; рыночные use cases требуют v2. Новая пустая БД инициализируется сразу v3 в одной транзакции. Существующие v1/v2 обновляются до v3 только явно через `migrate --apply`, с backup и проверкой неизменности после копирования; UUID сохраняются. Неизвестные версии/структуры и чужие непустые БД отвергаются. Код baseline v1 находится в `capital_observatory/catalog.py`, добавочная миграция v2 — в `capital_observatory/migrations.py`; версия фиксируется через `user_version` и журнал применений.

Импорт — добавление справочника и соответствий, без скрытого редактирования имеющихся фактов. Исправления и историчность меняющихся рыночных метаданных требуют отдельного use case; до него конфликтующий лот/валюта/ISIN блокирует импорт всей партии. `source_sha256` не является ключом идемпотентности: им служит стабильное соответствие namespace/value. При переименовании тикера нужен явный алиас или достоверный ISIN.

## Рыночное хранилище MD-02

| Таблица | Ключи и содержимое |
|---|---|
| `schema_migration` | PK version; name; фактический applied_at UTC |
| `data_source` | PK id UUID; UNIQUE code; name; kind legacy/manual/provider; access_status local_only/unverified/disabled |
| `market_quote_latest` | PK source_id/listing_id/field; value TEXT или NULL; unit, currency, observed_at, market_date, retrieved_at, quality, missing_reason, raw_market_time, recorded_at |
| `market_quote_daily` | PK source_id/listing_id/session_date/field/revision; поля наблюдения как latest; finality preliminary/confirmed; correction_reason |
| `fx_rate` | PK source_id/base_currency/quote_currency/rate_date/revision; rate TEXT за 1 ед. base, retrieved_at, recorded_at, quality, correction_reason |
| `market_import` | PK UUID; FK source_id; UNIQUE source_id/source_sha256; imported_at; status imported; warnings_json |
| `market_quote_correction` | PK UUID; FK source_id/listing_id; field, previous_json, replacement_json, reason, recorded_at; только явные исправления latest |

FK включены для источников и листингов. Quote field — price/accrued_interest/face_value/yield_pct/turnover/lot_size. Unit — currency_per_security/percent_of_face/percent_per_year/currency_amount/securities_per_lot/unknown, с валидацией совместимости field/unit/currency на application слое. Quality — verified/legacy_unverified/incomplete; для FX только первые два. Числа обрабатываются в Python Decimal, SQL SUM/CAST для денег не используется. Нулевой НКД допустим, нулевая цена/номинал/лот/FX — нет. Отсутствие содержит причину. Latest сохраняет отдельные даты по полям; partial merge не выдаётся за единый свежий срез.

Daily и FX читаются с максимальной revision на свой естественный ключ; `history=True` возвращает прежние исправления. `fx_rates(as_of=...)` возвращает наблюдения с датой действия не позже заданной, а не автоматическую валютную оценку. Цены latest не создают дневные close. `recorded_at` — время записи в БД, `retrieved_at` — известное время получения источником; они не используются вместо даты рыночного наблюдения.

Состояние сетевого цикла, попытки/успехи provider, lease и очередь ещё не реализованы (MD-05). Локальный import не считается успешным refresh. Не реализованы счета, портфели и ledger. Банковские и внебиржевые инструменты могут существовать без TradingListing; для них не создаётся вымышленная биржевая цена.

Подробности идентичности, ограничений и переноса: [ADR 0004](adr/0004-catalog-identity-and-import.md).
Рыночные ключи, исправления и ограничения: [ADR 0005](adr/0005-local-market-storage.md).

## Конфигурация источников MD-09 (v3)

| Таблица | Ключи и содержимое |
|---|---|
| `source_config_revision` | PK version > 0; recorded_at UTC; полный снимок конфигурации |
| `source_mapping` | PK version/source_id/dataset/scope/target; FK version и source_id; external_id, venue, board, market, unit, currency, semantics; UNIQUE version/source_id/dataset/external_id/venue/board/market |
| `source_policy` | PK version/scope/target/dataset; FK version; enabled, fallback_on |
| `source_policy_member` | PK version/scope/target/dataset/priority; FK политики и source_id; UNIQUE политика/source_id; priority=0 основной, далее резервы |

Datasets: latest/daily/metadata/payments/fx. Mapping scope: listing/instrument/fx; policy дополнительно допускает kind. Полиморфный target проверяется по каталогу application API, SQL FK для target нет. Новые версии создаются целиком одной транзакцией; предыдущие API не меняет. Миграция не создаёт назначений/источников и сохраняет старые UUID/наблюдения. Наборы, не реализованные адаптером, отклоняются; наличие поля dataset не создаёт загрузчик. Правила, миграция и ограничения — [ADR 0009](adr/0009-versioned-source-routing.md), команды и формат — [SOURCE_ROUTING](SOURCE_ROUTING.md).
