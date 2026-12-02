# Capital Observatory

Персональная система исследования инвестиций и управления портфелями. Рынок первой версии — РФ; приложение не совершает сделки автоматически.

На 03.12.2026 выполнены аудит, код MD-01–08, базовые MD-09, S1.0/S1.1 и **PF-01**: каталог/рынок, локальный сценарий покупок, справочники портфелей/счетов, связи N:M и выбор контекста. **259 offline-тестов проходят**, также на копии без legacy/data. Схема новой БД — v8, Python/Qt + SQLite и HTTP-only MOEX сохранены. Рабочие данные не переключены; реальные права/календарь не подтверждены. Следующий срез — PF-02/05 после согласования Q4; журнал операций и финансовая консолидация ещё не реализованы.

## Запуск локального приложения

PF-01: вкладка **«Портфели и счета»** и глобальный «Контекст» доступны на схеме v8. Создание/правки/архив, связи N:M и изоляция real/virtual реализованы без переноса остатков. Проверенную отдельную копию можно открыть через `.\Запустить.bat --db data/pf01-review/catalog.sqlite3`; launcher по умолчанию не переключён. Старые БД не обновляются при открытии. [Инструкция, API/CLI и ограничения](docs/PORTFOLIOS.md), [ADR 0018](docs/adr/0018-portfolio-account-directory.md).

S1.1: вкладка **«Позиции и покупки»** открывает JSON/XLSX только для чтения. Явно сопоставьте позиции с листингами и подтвердите исходные лоты, выберите политику или конкретный локальный кэш, затем оцените по БД. Старые данные требуют подтверждения предупреждений перед сценарием; пропуски/неизвестные единицы блокируют покупки. Цены из файла не используются, позиции не проводятся в ledger. CLI `positions ... --mapping ... --budget ...`. [Инструкция и ограничения](docs/PORTFOLIO_VIEW.md), [ADR 0017](docs/adr/0017-local-portfolio-snapshot.md).

S1.0: `python -m capital_observatory legacy-preview path/to/portfolio.json` (или `.xlsx`) проверяет прежний файл и выводит агрегаты/предупреждения без записи позиций, открытия БД и сети. Чистое ядро перенесено в `capital_observatory/legacy/`, использует Decimal, сохраняет buy-only baseline и исправляет перерасход при нулевом бюджете. Скрытого FX-refresh нет. Финансовый UI/качество локальных котировок — S1.1. [Контракт, проверки и ограничения](docs/LEGACY_TRANSITION.md), [согласованный Q6](docs/adr/0016-portable-legacy-decimal-baseline.md).

MD-08: во вкладке «Состояние данных» доступны даты успеха/попытки/котировок, охват, выбранный и фактический API, резерв, ошибки и паузы. Кнопка «Настроить источники…» открывает редактор mapping и наследуемых правил с preview/backup. CLI: `python -m capital_observatory --db data/catalog.sqlite3 data-status`. Схема v7 не менялась, нужны существующие v6+; права/охват/календарь настраиваются отдельно. [Инструкция и ограничения](docs/DATA_STATUS.md).

Для быстрого запуска в Windows дважды щёлкните [Запустить.bat](Запустить.bat) в корне. Скрипт сам находит Python 3.13+ с PySide6: сначала `.venv`/`venv`, затем PATH/`py` и стандартные каталоги Conda. Можно явно задать путь через `CAPITAL_OBSERVATORY_PYTHON`. Библиотеки автоматически не устанавливаются.

Без аргументов открывается `data/catalog.sqlite3`, если она уже существует; иначе — имеющаяся `data/md02-review/catalog.sqlite3`; при отсутствии обеих запускается пустая БД по умолчанию. Переданные аргументы используются напрямую, например `.\Запустить.bat --db data/md02-review/catalog.sqlite3`. Запуск работает независимо от текущей папки; при ошибке консоль остаётся открытой для чтения сообщения.

Требуется Python 3.13+; для GUI — прежняя зависимость `PySide6==6.12.0` из `requirements.txt`. CLI/сервис работают на stdlib. Из корня репозитория с выбранным Python:

```powershell
python -m capital_observatory
```

Запуск создаёт пустой `data/catalog.sqlite3` со схемой v8, без импорта, портфелей/счетов, охвата, календаря и подтверждений доступа. Существующие v1–v7 открываются без скрытого upgrade; для latest нужна v6, для загрузки daily — v7, для портфелей/счетов — v8. При запуске Qt однажды проверяется допуск ≥24 ч; в открытом приложении новых автоматических циклов нет. Без охвата/прав запросы не отправляются. Чтение и смена контекста используют БД, не запускают сеть. Неизвестные даты/единицы не придумываются.

Проверенная копия MD-02 с 28 инструментами/листингами, 140 quote fields и 54 сохранёнными курсами доступна локально:

```powershell
python -m capital_observatory --db data/md02-review/catalog.sqlite3
```

Команды каталога (offline):

```powershell
python -m capital_observatory --db data/catalog.sqlite3 init
python -m capital_observatory --db data/catalog.sqlite3 preview path/to/legacy.json
python -m capital_observatory --db data/catalog.sqlite3 import path/to/legacy.json --apply
python -m capital_observatory --db data/catalog.sqlite3 list
```

Миграция своей отдельной копии v1–v7 до v8 и работа с сохранённым рыночным кэшем:

```powershell
python -m capital_observatory --db data/catalog.sqlite3 migrate --apply
python -m capital_observatory --db data/catalog.sqlite3 market-preview path/to/legacy.json
python -m capital_observatory --db data/catalog.sqlite3 market-import path/to/legacy.json --apply
python -m capital_observatory --db data/catalog.sqlite3 market
```

Миграция сохраняет UUID, создаёт backup и откатывается целиком при сбое; повтор безопасен. Market import требует уже перенесённый справочник с тем же scope и точный листинг. Котировки/FX читаются из локального JSON как непроверенный кэш: неоднозначный legacy `market_time` сохранён исходной строкой, дата цены и её единицы остаются неизвестными. `updated` — время получения, не цена на эту дату. Нулевые номиналы явно отмечаются отсутствующими с причиной; нулевой НКД допустим. Daily из latest не создаётся. Время локального импорта показано отдельно, дата успешного refresh появляется только после полного разрешённого цикла. Подробности — [ADR 0005](docs/adr/0005-local-market-storage.md).

Для независимого legacy-набора задайте собственный `--scope` в preview/import; прежний scope нельзя переиспользовать для других инструментов с совпавшими тикерами. После preview GUI применяет тот же снимок; CLI `import --apply` сам выводит preview и применяет его, флаг означает явный запрос на запись. Изменение известного лота/валюты/ISIN или коллизия листинга блокирует всю партию. Команды справочника `preview/import` не переносят позиции, деньги, цели, котировки и FX; для сохранённого рынка предусмотрены отдельные `market-preview/market-import`. Схема и API описаны в [DATA_MODEL](docs/DATA_MODEL.md) и [ADR 0004](docs/adr/0004-catalog-identity-and-import.md).

MD-03: просмотр уже сохранённого JSON ISS для существующего листинга, без сети и записи:

```powershell
python -m capital_observatory --db data/catalog.sqlite3 moex-preview path/to/response.json --listing UUID --market bonds --retrieved-at 2026-11-29T12:00:00+03:00
```

Адаптер использует HTTP без TLS/сертификатов, запрещает redirect и не вызывается при запуске GUI. У LAST без полной даты качество incomplete; PREVPRICE имеет свою PREVDATE. Котировки не превращаются автоматически в дневную историю. Проверенные официальные источники, единицы, ограничения и статус прав `unverified` описаны в [MOEX_ISS](docs/MOEX_ISS.md). MD-04 завершён; обновление приложения — MD-05.

В текущем окружении `python` указывает на WindowsApps alias. Вместо него используйте `& 'C:\ProgramData\miniconda3\python.exe'` с теми же аргументами. Новые зависимости в этой итерации не устанавливались.

## Проверки нового модуля

MD-05.1: сохранённый coordinator, общий lease/worker lock, правило ≥24 ч, ручной интервал, фиксация маршрутов и охвата, durable паузы 429/403/breaker. Состояние можно читать без сетевых запросов:

Автоматическое обновление планируется только при запуске приложения, если наступил разрешённый срок. Пока приложение открыто, новых циклов по таймеру нет; при закрытом приложении запросов нет. Ручная кнопка остаётся отдельным действием пользователя. Решение владельца — [ADR 0011](docs/adr/0011-startup-only-refresh.md).

```powershell
python -m capital_observatory --db data/md05-review/catalog.sqlite3 sync-status
```

Qt показывает сохранённые даты успеха/попытки и результат. MD-06 добавляет безопасную запись результата, историю происхождения и выбор факта из БД по политике: [MARKET_RESULTS](docs/MARKET_RESULTS.md), [ADR 0012](docs/adr/0012-validated-market-results.md). CLI `market-resolve` выводит фактический источник, резерв, точные наблюдения и предупреждения; Qt «Происхождение» показывает попытки и причины. MD-05.2 подключил executor, одну проверку при запуске и ручную кнопку с проверкой доступа. Реальные права MOEX/live smoke не подтверждены. [Настройка охвата, допуска и команды](docs/REFRESH_EXECUTOR.md). Подробности coordinator — [REFRESH_COORDINATOR](docs/REFRESH_COORDINATOR.md).

MD-09: сохранённые версии назначений и внешних ID, приоритет листинг → инструмент → тип, реестр возможностей и offline выбор источника доступны через `sources`, `sources-preview`, `sources-apply --apply`, `source-resolve`. [Формат и команды](docs/SOURCE_ROUTING.md), [ADR 0009](docs/adr/0009-versioned-source-routing.md). Настройка не обращается к API и не меняет котировки; Qt-редактор остаётся MD-08; исполнение резерва добавлено в MD-05.2.

```powershell
python tools/check.py
python tools/render_catalog.py
python tools/render_market_results.py
```

Тесты используют синтетические fixtures, временные SQLite и QSettings; сеть запрещена. Не требуют `.old_project`, личного JSON/XLSX или фиксированного пути Python. Рендер создаёт синтетические снимки Paper/Graphite в `artifacts/md01/`, `artifacts/md02/` и `artifacts/md06/`; системные шрифты берутся локально, IBM Plex не включён в поставку. Перенос v4→v5 на новую копию с восстановлением backup проверяется через `python tools/verify_market_results.py --source data/md05-review/catalog.sqlite3 --directory data/new-md06-review`.

Отдельная opt-in проверка настоящего справочника в этом окружении:

```powershell
python tools/verify_catalog_legacy.py
python tools/verify_market_storage.py
```

Она создаёт `data/md01-review/` с приватным исходником, БД, mapping и backup; проверяет 28 инструментов/28 листингов, повторный импорт, восстановление backup и неизменность reference. Печатает только агрегаты. Новая версия исходника требует нового `--directory data/имя-копии`. Это локальная проверочная копия, а не независимый внешний backup владельца перед переключением рабочего хранения.

`verify_market_storage.py` копирует прежнюю MD-01 review-БД в отдельную `data/md02-review/`, применяет v1→v2, переносит имеющийся кэш и проверяет повтор/backup/restore. Сохраняет приватный preview, печатает только агрегаты. MD-01 и legacy остаются неизменными. Daily на настоящей копии пуст: достоверной дневной истории в исходнике нет. В тестовых рендерах daily — явно синтетический пример вне production.

Миграция v2→v3 проверена отдельно через `tools/verify_source_routing.py --source data/md02-review/catalog.sqlite3 --directory data/md09-review`: все прежние строки, UUID, 140 полей котировок и 54 FX сохранены, backup реально восстановлен в v2. Исходная MD-02 БД неизменна. Скрипт требует новый каталог при повторе; рабочий launcher не переключён.

## Документация

MD-07 выполнен и проверен offline: инкрементальная MOEX daily история, явный календарь/finality, атомарная точка продолжения и ручной backfill через общую очередь. [Настройка календаря, CLI и UI](docs/DAILY_HISTORY.md), [ADR 0014](docs/adr/0014-incremental-daily-history.md). Реальные календарь/права не настроены, live smoke не проводился. Следующий шаг — MD-08. Проверенная v7-копия находится в `data/md07-review/catalog.sqlite3`; launcher не переключён.

- [Правила работы](AGENTS.md), [требования](docs/REQUIREMENTS.md), [дорожная карта](docs/ROADMAP.md).
- [Результаты аудита](docs/AUDIT.md), [план миграции и отката](docs/MIGRATION_PLAN.md).
- [Уточнённый backlog этапов 1–3](docs/BACKLOG.md), [предлагаемые решения](docs/adr/README.md), [состояние работ](docs/PROGRESS.md).
- [Рыночные данные](docs/MARKET_DATA.md), [методики](docs/FINANCIAL_METHODS.md), [приёмка](docs/ACCEPTANCE.md).

## Воспроизводимая проверка этапа 0

В текущем окружении доступны Python 3.13.15 и PySide6 6.12.0 в Miniconda. Новые зависимости не устанавливались. Команда из корня проекта:

```powershell
& 'C:\ProgramData\miniconda3\python.exe' tools/audit_legacy.py --tests
```

Скрипт запрещает сетевые соединения, читает старый JSON/XLSX, проверяет синтетические расчёты, запускает три экрана Qt в `offscreen` на временной копии данных и существующие тесты. Сравнивает SHA-256 файлов старого проекта до/после; суммы реального портфеля, тикеры и хеши не печатает. Без `--tests` выполняются инвентаризация, контрольные расчёты и запуск Qt. При отсутствии локальной `.old_project` скрипт сообщает об этом, не создавая демонстрационный портфель.

Исходная команда тестов:

```powershell
Push-Location .old_project/portfolio-moex
try {
    & 'C:\ProgramData\miniconda3\python.exe' -m unittest -v
} finally {
    Pop-Location
}
```

На другой машине следует указать Python с уже установленными зависимостями из старого `requirements.txt`. Команда `python` в PATH на проверенной машине указывает на неработающий WindowsApps alias; используйте явный путь.

## Запуск старого приложения вручную

```powershell
Push-Location .old_project/portfolio-moex
try {
    & 'C:\ProgramData\miniconda3\python.exe' -m portfolio_moex
} finally {
    Pop-Location
}
```

Этот запуск использует настоящий локальный JSON. Кнопки изменения/импорта/обновления сохраняют данные; для безопасной проверки используйте инструмент аудита выше. Старый HTTP-only адаптер и обновление FX перед расчётом ещё не приведены к новой политике. Полноценный интерактивный запуск BAT в этой итерации не проверялся.

## Соглашения репозитория

`.editorconfig` задаёт UTF-8 и отступы, `.gitattributes` — окончания строк и бинарные форматы. `.gitignore` исключает старый проект, окружения, кэши, секреты, БД с журналами, рабочие импорты/экспорты/документы и сборки. Обезличенные fixtures размещаются в `tests/fixtures/`; миграции, lockfiles зависимостей и `.env.example` должны отслеживаться. Личные документы хранить в исключённых runtime-каталогах, а не в `docs/`.

Следующий срез — S2.2 / PF-02/05 и часть PF-06: журнал и производные позиции/деньги после согласования Q4. PF-01 управляет метаданными, не вычисляет капитал. Реальный импорт требует Q3/Q4, backup и согласованного preview; live обновление — подтверждения прав источников/календаря.
