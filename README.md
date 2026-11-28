# Capital Observatory

Персональная система исследования инвестиций и управления портфелями. Рынок первой версии — РФ; приложение не совершает сделки автоматически.

На 29.11.2026 проверены AUD-01–AUD-05, выполнены MD-01 и MD-02: общий каталог с UUID/листингами и локальное хранилище latest/daily/FX с источниками, качеством и версиями исправлений. Доступны Python API, CLI и Qt. Владелец подтвердил Python/Qt + SQLite. Исходный прототип остаётся в `.old_project/portfolio-moex` без изменений и исключён из Git с личными данными. Сетевые адаптеры, обновление и старые финансовые экраны ещё не подключены.

## Запуск локального приложения

Требуется Python 3.13+; для GUI — прежняя зависимость `PySide6==6.12.0` из `requirements.txt`. CLI/сервис работают на stdlib. Из корня репозитория с выбранным Python:

```powershell
python -m capital_observatory
```

Запуск создаёт пустой `data/catalog.sqlite3` со схемой v2, без автоматического импорта и сетевых запросов. Существующая v1 читается как справочник без скрытого upgrade; для рынка требуется явная миграция. В GUI доступны поиск каталога, темы Paper/Graphite, отдельные preview справочника и рыночного кэша, вкладки latest/daily/FX. Перед применением создаётся backup SQLite. Неизвестные даты, единицы цены, типы и ISIN не придумываются; полные длинные значения доступны в подсказках и CLI.

Проверенная копия MD-02 с 28 инструментами/листингами, 140 quote fields и 54 сохранёнными курсами доступна локально:

```powershell
python -m capital_observatory --db data/md02-review/catalog.sqlite3
```

CLI (все команды offline):

```powershell
python -m capital_observatory --db data/catalog.sqlite3 init
python -m capital_observatory --db data/catalog.sqlite3 preview path/to/legacy.json
python -m capital_observatory --db data/catalog.sqlite3 import path/to/legacy.json --apply
python -m capital_observatory --db data/catalog.sqlite3 list
```

Миграция своей копии v1 и работа с сохранённым рыночным кэшем:

```powershell
python -m capital_observatory --db data/catalog.sqlite3 migrate --apply
python -m capital_observatory --db data/catalog.sqlite3 market-preview path/to/legacy.json
python -m capital_observatory --db data/catalog.sqlite3 market-import path/to/legacy.json --apply
python -m capital_observatory --db data/catalog.sqlite3 market
```

Миграция сохраняет UUID, создаёт backup и откатывается целиком при сбое; повтор безопасен. Market import требует уже перенесённый справочник с тем же scope и точный листинг. Котировки/FX читаются из локального JSON как непроверенный кэш: неоднозначный legacy `market_time` сохранён исходной строкой, дата цены и её единицы остаются неизвестными. `updated` — время получения, не цена на эту дату. Нулевые номиналы явно отмечаются отсутствующими с причиной; нулевой НКД допустим. Daily из latest не создаётся. Время локального импорта показано отдельно, дата успешного refresh отсутствует до MD-05. Подробности — [ADR 0005](docs/adr/0005-local-market-storage.md).

Для независимого legacy-набора задайте собственный `--scope` в preview/import; прежний scope нельзя переиспользовать для других инструментов с совпавшими тикерами. После preview GUI применяет тот же снимок; CLI `import --apply` сам выводит preview и применяет его, флаг означает явный запрос на запись. Изменение известного лота/валюты/ISIN или коллизия листинга блокирует всю партию. Команды справочника `preview/import` не переносят позиции, деньги, цели, котировки и FX; для сохранённого рынка предусмотрены отдельные `market-preview/market-import`. Схема и API описаны в [DATA_MODEL](docs/DATA_MODEL.md) и [ADR 0004](docs/adr/0004-catalog-identity-and-import.md).

В текущем окружении `python` указывает на WindowsApps alias. Вместо него используйте `& 'C:\ProgramData\miniconda3\python.exe'` с теми же аргументами. Новые зависимости в этой итерации не устанавливались.

## Проверки нового модуля

```powershell
python tools/check.py
python tools/render_catalog.py
```

Тесты используют синтетические fixtures, временные SQLite и QSettings; сеть запрещена. Не требуют `.old_project`, личного JSON/XLSX или фиксированного пути Python. Рендер создаёт синтетические снимки Paper/Graphite в `artifacts/md01/` и `artifacts/md02/`; системные шрифты берутся локально, IBM Plex не включён в поставку.

Отдельная opt-in проверка настоящего справочника в этом окружении:

```powershell
python tools/verify_catalog_legacy.py
python tools/verify_market_storage.py
```

Она создаёт `data/md01-review/` с приватным исходником, БД, mapping и backup; проверяет 28 инструментов/28 листингов, повторный импорт, восстановление backup и неизменность reference. Печатает только агрегаты. Новая версия исходника требует нового `--directory data/имя-копии`. Это локальная проверочная копия, а не независимый внешний backup владельца перед переключением рабочего хранения.

`verify_market_storage.py` копирует прежнюю MD-01 review-БД в отдельную `data/md02-review/`, применяет v1→v2, переносит имеющийся кэш и проверяет повтор/backup/restore. Сохраняет приватный preview, печатает только агрегаты. MD-01 и legacy остаются неизменными. Daily на настоящей копии пуст: достоверной дневной истории в исходнике нет. В тестовых рендерах daily — явно синтетический пример вне production.

## Документация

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

Следующий шаг — MD-03: проверка официальных контрактов/условий источников и адаптер с синтетическими контрактными fixtures. S1.0 и подключение старых экранов/расчётов через сервис остаются отдельными интеграционными задачами. Полный offline анализ/ребалансировка из БД пока не готовы; импорт реальных позиций требует Q3/Q4 и согласованного preview.
