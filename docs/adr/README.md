# Architecture Decision Records

Создавать записи при существенном выборе технологии, модели учёта, миграции, источника данных или методики. Не переписывать историческое решение задним числом; новое решение может заменить старое.

Шаблон файла `NNNN-short-title.md`:
- Заголовок, дата, статус (proposed / accepted / superseded).
- Контекст и ограничения.
- Рассмотренные варианты.
- Решение и причины.
- Последствия, риски, миграция/откат.
- Связанные требования и тесты.

Исходное направление уже задано в ARCHITECTURE.md: модульный монолит, общая рыночная база, независимые портфели и единый 24-часовой refresh coordinator. Конкретные решения по реализации фиксировать после аудита.

## Реестр после аудита 28.11.2026

MD-05.2: [0013 — исполнитель с явным охватом и допуском](0013-gated-refresh-executor.md), реализовано по поручению владельца. Схема v6, startup/manual Qt/CLI, единая очередь и разрешённый резерв. Права MOEX не подтверждены автоматически.

| ADR | Статус | Предмет согласования |
|---|---|---|
| [0001](0001-local-runtime-and-code-reuse.md) | accepted для первого локального среза | Python/Qt, application API |
| [0002](0002-exact-storage-and-opening-balances.md) | частично accepted (Q2) | SQLite/Decimal подтверждены; ledger и opening balances требуют Q3/Q4/Q6 |
| [0003](0003-central-market-refresh.md) | proposed | Реализация общего coordinator и нового контракта адаптера |
| [0004](0004-catalog-identity-and-import.md) | accepted для MD-01 | UUID, листинги, namespace mapping, схема v1 и безопасный перенос справочника |
| [0005](0005-local-market-storage.md) | accepted для MD-02 | Миграция v1→v2, latest по полям, daily/FX с ревизиями, источники, локальный cache import |
| [0006](0006-moex-http-adapter.md) | accepted для MD-03 | HTTP-only MOEX по решению владельца, строгий adapter/DTO и локальный preview; права источника unverified |
| [0007](0007-per-instrument-data-sources.md) | accepted как направление; базовые срезы реализованы в ADR 0009 | Несколько API, назначения по инструменту/листингу и набору, общий coordinator и явный резерв; дополнительные поставщики не выбраны |
| [0008](0008-provider-request-queue.md) | accepted для MD-04 | Общая очередь с бюджетами/паузами по API, пакетирование и проверка пагинации MOEX; без scheduler и записи данных |
| [0009](0009-versioned-source-routing.md) | accepted для базовых срезов MD-09 | SQLite v3, история mapping/назначений, offline реестр контрактов/resolver и CLI; без исполнения и нового API |
| [0010](0010-persistent-refresh-lifecycle.md) | accepted для MD-05.1; timer заменён ADR 0011 | SQLite v4, общий жизненный цикл/lease, системная блокировка worker, durable паузы очереди; live executor и стартовая проверка/ручная кнопка остаются MD-05.2/06 |
| [0011](0011-startup-only-refresh.md) | accepted по указанию владельца | Только одна автоматическая проверка при запуске приложения; заменяет планы фонового таймера в ADR 0003/0010. Ручная команда и ограничения ≥24 ч сохранены |
| [0012](0012-validated-market-results.md) | accepted для MD-06 | SQLite v5, атомарный validated writer/receipt, чтение по политике и объяснимый резерв; executor остаётся MD-05.2 |

Статус proposed не означает одобрение владельцем. Обязательная политика MARKET_DATA действует независимо от согласования деталей реализации.

S1.1: [0017](0017-local-portfolio-snapshot.md) — принято для реализации; явное read-only сопоставление позиций, локальный market snapshot с датами/качеством, подтверждение предупреждений и чистый сценарий покупок, без новых таблиц/операций.

PF-01: [0018](0018-portfolio-account-directory.md) — принято для реализации; SQLite v8, Portfolio/Account/N:M, SQL/application изоляция real/virtual, CRUD/архив/revision и глобальный контекст, без ledger/остатков/импорта.

MD-07: [0014](0014-incremental-daily-history.md) — принято для реализации; SQLite v7, явный календарь, диапазоны/пагинация общей очереди, атомарный checkpoint и ручное продолжение. Реальные права/календарь отдельно.

MD-08: [0015](0015-offline-data-status-editor.md) — принято в рамках MD-08; локальная диагностика, редактор с preview/backup, прежняя схема v7, без сетевых вызовов при чтении/настройке.

S1.0: [0016](0016-portable-legacy-decimal-baseline.md) — принято, Q6 подтверждён владельцем; выборочный перенос чистого Decimal-ядра/валидации/read-only JSON/XLSX и синтетические регрессии без reference. Финансовый UI и чтение рынка через локальный сервис — S1.1.
