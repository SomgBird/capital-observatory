# Capital Observatory

Персональная система исследования инвестиций и управления портфелями. Рынок первой версии — РФ; приложение не совершает сделки автоматически.

На 28.11.2026 проверены AUD-01–AUD-05 и выполнен MD-01: самостоятельный общий каталог инструментов с UUID, несколькими листингами, SQLite, Python API, CLI и Qt-интерфейсом. Владелец подтвердил локальный Python/Qt + SQLite. Исходный прототип остаётся в `.old_project/portfolio-moex` без изменений и исключён из Git с личными данными. Финансовые расчёты и рынок ещё не подключены к новому каталогу.

## Запуск каталога MD-01

Требуется Python 3.13+; для GUI — прежняя зависимость `PySide6==6.12.0` из `requirements.txt`. CLI/сервис работают на stdlib. Из корня репозитория с выбранным Python:

```powershell
python -m capital_observatory
```

Запуск создаёт пустой `data/catalog.sqlite3`, без автоматического импорта и сетевых запросов. В GUI доступны поиск, темы Paper/Graphite, preview legacy JSON и перенос только справочника. Перед применением создаётся backup SQLite. UUID и листинги видны в таблице; типы и ISIN не придумываются из групп портфеля. Полные длинные значения доступны в подсказках и CLI.

Проверенная копия справочника 28 инструментов доступна локально:

```powershell
python -m capital_observatory --db data/md01-review/catalog.sqlite3
```

CLI (все команды offline):

```powershell
python -m capital_observatory --db data/catalog.sqlite3 init
python -m capital_observatory --db data/catalog.sqlite3 preview path/to/legacy.json
python -m capital_observatory --db data/catalog.sqlite3 import path/to/legacy.json --apply
python -m capital_observatory --db data/catalog.sqlite3 list
```

Для независимого legacy-набора задайте собственный `--scope` в preview/import; прежний scope нельзя переиспользовать для других инструментов с совпавшими тикерами. После preview GUI применяет тот же снимок; CLI `import --apply` сам выводит preview и применяет его, флаг означает явный запрос на запись. Изменение известного лота/валюты/ISIN или коллизия листинга блокирует всю партию. Позиции, деньги, цели, котировки и FX не импортируются. Схема и API описаны в [DATA_MODEL](docs/DATA_MODEL.md) и [ADR 0004](docs/adr/0004-catalog-identity-and-import.md).

В текущем окружении `python` указывает на WindowsApps alias. Вместо него используйте `& 'C:\ProgramData\miniconda3\python.exe'` с теми же аргументами. Новые зависимости в этой итерации не устанавливались.

## Проверки нового модуля

```powershell
python tools/check.py
python tools/render_catalog.py
```

Тесты используют синтетический fixture, временные SQLite и QSettings; сеть запрещена. Не требуют `.old_project`, личного JSON/XLSX или фиксированного пути Python. Рендер создаёт синтетические снимки Paper/Graphite в `artifacts/md01/`; системные шрифты берутся локально, IBM Plex не включён в поставку.

Отдельная opt-in проверка настоящего справочника в этом окружении:

```powershell
python tools/verify_catalog_legacy.py
```

Она создаёт `data/md01-review/` с приватным исходником, БД, mapping и backup; проверяет 28 инструментов/28 листингов, повторный импорт, восстановление backup и неизменность reference. Печатает только агрегаты. Новая версия исходника требует нового `--directory data/имя-копии`. Это локальная проверочная копия, а не независимый внешний backup владельца перед переключением рабочего хранения.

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

Следующий шаг — MD-02: рыночное хранилище latest/daily/FX и миграция v1, затем подключение чтения старых экранов через сервис с выборочным переносом и обезличиванием регрессионных тестов. Условия источников — MD-03; импорт реальных позиций требует отдельных Q3/Q4 и согласованного preview.
