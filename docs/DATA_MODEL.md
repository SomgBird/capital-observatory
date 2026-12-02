# Реализованная модель данных

Актуально после PF-01 (03.12.2026): новая БД — **v8**, прежние v1–v7 открываются без upgrade. Все инструменты/наблюдения/источники по-прежнему общие, не имеют portfolio_id. Добавлены только пустые справочники и связи ниже; финансовых остатков/ledger ещё нет. Остальные разделы сохраняют историю срезов.

## Портфели и счета PF-01 (v8)

| Таблица | Ключи и содержимое |
|---|---|
| `portfolio` | PK UUID; name/description/base_currency, real/virtual, active/archived, nullable horizon_date, goal/benchmark/notes/risk_level (текст), created_at/updated_at UTC, revision integer > 0 |
| `account` | PK UUID; name, account_type broker/iis/bank/cash/virtual, institution/description/notes/restrictions (текст), status, created_at/updated_at UTC, revision |
| `portfolio_account` | Составной PK portfolio_id/account_id, FK RESTRICT на обе сущности, created_at UTC; индекс account_id/portfolio_id |

Триггеры: неизменность идентичности/домена real/virtual и валюты портфеля; совместимость и активность при новой связи; UPDATE связи запрещён. Существующие архивные связи сохраняются. Дубликат связи — no-op в API, PK в SQL. Сервис требует актуальную revision при изменении/удалении; удаление связанных записей запрещено. Будущий ledger дополнительно должен ссылаться на использованные сущности/связи. Поля текста не заменяют будущие Goal/Strategy/rules и не вычисляют стоимость. [Контракт](PORTFOLIOS.md), [ADR 0018](adr/0018-portfolio-account-directory.md).

Историческая сводка MD-07:

На 02.12.2026 реализованы MD-01–07 и базовая конфигурация MD-09 (текущая схема v7). Все перечисленные таблицы общие и не имеют `portfolio_id`. Исторические разделы ниже показывают порядок добавления схем; новые БД создаются v7, прежние v1–v6 открываются без скрытого upgrade.

## Дневная история MD-07 (v7)

| Таблица | Ключи и содержимое |
|---|---|
| `history_calendar_revision` | PK version; recorded_at UTC; полный неизменяемый JSON настроек по листингам, диапазоны, TRADEDATE/final_after, основание/автор |
| `history_range` | PK/FK `(run_id,task_key)` к market_result; source_id, calendar_version, from_date/till_date, nullable confirmed_through, точный mapping_json/adapter_version |

Диапазон/календарь заморожены в `sync_task.plan_json.history` до запросов. Checkpoint вставляется с наблюдениями/receipt/статусом в одну транзакцию. Пустой подтверждённый неторговый диапазон может иметь receipt без цен. Миграция только добавляет пустые таблицы и журнал версии; старые строки не перестраиваются. [Контракт](DAILY_HISTORY.md), [ADR 0014](adr/0014-incremental-daily-history.md).

| Таблица | Ключи и содержимое |
|---|---|
| `instrument` | PK `id` UUID; `name`; `kind`; nullable UNIQUE `isin`; nullable `face_currency`; `status` |
| `trading_listing` | PK `id` UUID; FK `instrument_id` RESTRICT; UNIQUE `(venue, board, symbol)`; nullable `trading_currency`, `settlement_currency`, `lot_size` |
| `external_identifier` | PK `(namespace, value)`; FK `instrument_id` RESTRICT; nullable `source_sha256` первого переноса |

`instrument` 1:N `trading_listing` и 1:N `external_identifier`. FK включены на каждом соединении. Имена и типы валидируются application API. ISIN дополнительно проверяется по контрольной цифре. Лоты хранятся в TEXT, возвращаются Decimal; финансовых SQL-агрегаций нет. Отсутствие значения — SQL NULL, неизвестный тип/статус — явный `unknown`.

MD-01 v1 остаётся поддерживаемым для чтения каталога; локальные рыночные use cases требуют v2. Новая пустая БД инициализируется сразу v7 в одной транзакции. Существующие v1–v6 обновляются до v7 только явно через `migrate --apply`, с backup и проверкой неизменности после копирования; UUID сохраняются. Неизвестные версии/структуры и чужие непустые БД отвергаются. Код baseline v1 находится в `capital_observatory/catalog.py`, добавочные миграции — в `capital_observatory/migrations.py`; версия фиксируется через `user_version` и журнал применений.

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

Состояние жизненного цикла/lease/очереди реализовано в MD-05.1 (см. ниже); исполнитель подключён в MD-05.2 с отдельным допуском. Локальный import не считается успешным refresh. Не реализованы счета, портфели и ledger. Банковские и внебиржевые инструменты могут существовать без TradingListing; для них не создаётся вымышленная биржевая цена.

Подробности идентичности, ограничений и переноса: [ADR 0004](adr/0004-catalog-identity-and-import.md).
Рыночные ключи, исправления и ограничения: [ADR 0005](adr/0005-local-market-storage.md).

## Охват и допуск MD-05.2 (v6)

Актуальная схема новой БД — v6; старые v1–v5 открываются без upgrade. Добавлены только `refresh_scope_revision(version PK, recorded_at, requests_json)` и `source_access_revision(id PK, source_id FK, dataset, adapter_version, enabled, evidence, confirmed_by, recorded_at, expires_at)`, индекс source/dataset/id. Предыдущие таблицы и их ограничения не перестраиваются. Охват хранит полную версию RouteRequest; полиморфные UUID/валютные пары проверяются application API. Подтверждение или отзыв доступа — отдельная неизменяемая запись, актуально последнее решение данного source/dataset при совпадении версии адаптера и действующем сроке. `data_source.access_status` остаётся прежним; `unverified` без подтверждения не даёт сеть, `disabled` запрещает её всегда.

Миграция не заполняет новые таблицы и не назначает весь каталог. В run сохраняются фактические запросы и frozen routes, поэтому смена текущего охвата не меняет результат старого запуска. [ADR 0013](adr/0013-gated-refresh-executor.md), [REFRESH_EXECUTOR](REFRESH_EXECUTOR.md).

## Конфигурация источников MD-09 (v3)

| Таблица | Ключи и содержимое |
|---|---|
| `source_config_revision` | PK version > 0; recorded_at UTC; полный снимок конфигурации |
| `source_mapping` | PK version/source_id/dataset/scope/target; FK version и source_id; external_id, venue, board, market, unit, currency, semantics; UNIQUE version/source_id/dataset/external_id/venue/board/market |
| `source_policy` | PK version/scope/target/dataset; FK version; enabled, fallback_on |
| `source_policy_member` | PK version/scope/target/dataset/priority; FK политики и source_id; UNIQUE политика/source_id; priority=0 основной, далее резервы |

Datasets: latest/daily/metadata/payments/fx. Mapping scope: listing/instrument/fx; policy дополнительно допускает kind. Полиморфный target проверяется по каталогу application API, SQL FK для target нет. Новые версии создаются целиком одной транзакцией; предыдущие API не меняет. Миграция не создаёт назначений/источников и сохраняет старые UUID/наблюдения. Наборы, не реализованные адаптером, отклоняются; наличие поля dataset не создаёт загрузчик. Правила, миграция и ограничения — [ADR 0009](adr/0009-versioned-source-routing.md), команды и формат — [SOURCE_ROUTING](SOURCE_ROUTING.md).

## Координатор MD-05.1 (v4)

| Таблица | Ключи и содержимое |
|---|---|
| `sync_run` | PK UUID, уникальный token владения, trigger, configuration_version (включая пустую 0), started/finished/lease_until UTC, status |
| `sync_state` | Singleton id=1, last_attempt/finished/success, last_status, next_auto_due, FK active_run_id, last_manual_at |
| `sync_task` | PK run_id/task_key; request_json и полный plan_json, status/error_code, фактический primary source_id, finished/observed_at |
| `sync_dataset_state` | PK task_key (SHA-256 канонического RouteRequest), последняя попытка/успех, observed_at, last_status, source_id, error_code |
| `sync_provider_state` | PK adapter code; UTC next_allowed_at/circuit_until (или `infinity`), blocked, failures, requests, last_http_status, updated_at |

Миграция до v4 добавляет только начальный singleton без дат и статуса успеха. История run/task хранит полный снимок маршрута, поэтому текущие метаданные не изменяют уже созданное задание. Raw exception/credentials не сохраняются. JSON содержит идентификаторы/единицы, не финансовые float. Денежное хранилище осталось прежним TEXT/Decimal. [Контракт и ограничения](REFRESH_COORDINATOR.md).

## Проверенные результаты MD-06 (v5)

`market_result`: PK `(run_id, task_key)` и составной FK к `sync_task`; `source_id` FK фактического источника, `checked_at` UTC, `failures_json`, `observations_json`, `warnings_json`, nullable `correction_reason`. Одна неизменяемая запись на успешный task содержит точные post-merge значения/даты/ревизии (Decimal в JSON строками), необходимые для воспроизведения результата. Версия политики и полный mapping доступны через связанный `sync_task.plan_json`. `sync_task.source_id` теперь может быть разрешённым резервом; success/receipt/merge пишутся одной транзакцией.

Новая БД создаётся v5. Прежние v1–v4 открываются без скрытого upgrade; явный `migrate --apply` создаёт backup и доводит выбранную копию до v5. Миграция v5 добавляет только пустую таблицу, без наблюдений, назначений и выдуманного успеха. Latest остаётся ограниченным хранилищем по полям; receipt относится к аудиту заданий, а не внутридневному ценовому ряду. Чтение текущего выбора и конкретного run — [MARKET_RESULTS](MARKET_RESULTS.md); решение/границы — [ADR 0012](adr/0012-validated-market-results.md).
