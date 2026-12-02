# MD-09: конфигурация и offline выбор источника

Базовый срез выполнен 02.12.2026. `source_routing.py` готовит план; он не запрашивает API, не выбирает фактическую котировку и не меняет рынок. Qt-редактор источников и Data Status остаются в MD-08. Production-реестр содержит только `moex`, latest/daily для явно заданных shares/bonds. Дополнительный поставщик пока не подключён.

## Работа на своей копии

```powershell
python -m capital_observatory --db data/my-review/catalog.sqlite3 migrate --apply
python -m capital_observatory --db data/my-review/catalog.sqlite3 source-add moex "MOEX ISS" --apply
python -m capital_observatory --db data/my-review/catalog.sqlite3 sources
python -m capital_observatory --db data/my-review/catalog.sqlite3 sources-preview path/to/sources.json
python -m capital_observatory --db data/my-review/catalog.sqlite3 sources-apply path/to/sources.json --apply
python -m capital_observatory --db data/my-review/catalog.sqlite3 source-resolve --scope listing --target LISTING_UUID --dataset latest --unit currency_per_security --currency RUB --semantics snapshot
```

`source-add` регистрирует только известный контракт, сохраняет backup, не обновляет уже существующий source и не подтверждает доступ: статус `unverified`. UUID источника и листинга брать из `sources` и `list`; не переименовывать автоматически legacy-источники. Миграция не назначает MOEX всем бумагам. Команды чтения и preview не изменяют байты БД. `sources-apply --apply` проверяет и применяет один файл, возвращает сохранённый снимок/предупреждения, версию и путь backup; флаг явно разрешает запись. Повтор старой base_version отвергается.

## Формат полного снимка

Ниже **шаблон, не готовые данные**: значения в угловых скобках заменить подтверждёнными идентификаторами/метаданными. Не помещать сюда токены, credentials и URL.

```json
{
  "base_version": 0,
  "mappings": [
    {
      "source_id": "<UUID источника moex>",
      "dataset": "latest",
      "scope": "listing",
      "target": "<UUID листинга>",
      "external_id": "<SECID>",
      "venue": "MOEX",
      "board": "<BOARDID>",
      "market": "shares",
      "unit": "currency_per_security",
      "currency": "RUB",
      "semantics": "snapshot"
    }
  ],
  "policies": [
    {
      "scope": "listing",
      "target": "<UUID листинга>",
      "dataset": "latest",
      "sources": ["<UUID источника moex>"],
      "enabled": true,
      "fallback_on": "never"
    }
  ]
}
```

Файл ограничен 2 MB; повтор ключей и неизвестные поля отвергаются. `base_version` — текущая версия из `sources`, 0 до первой записи. Снимок полностью заменяет активную конфигурацию новой версией; пропущенные назначения перестают действовать в ней, прежняя версия сохраняется. API `configuration(version)`/CLI `source-resolve --version N` доступны для диагностики прежних назначений. Рынок, UUID, ledger и история цен не переписываются.

`sources` — уникальный упорядоченный список: основной, затем явно разрешённые резервы. `fallback_on` — `never` по умолчанию либо `temporary_unavailable`. Паузы 429, запреты 403, лицензия, schema/mapping и отсутствие данных не разрешают резерв. `RoutePlan.select(failures)` — чистая проверка последовательных причин, не сетевая операция и не авторизация доступа. Протокол фиксации фактического источника/причины реализован в MD-06; сетевое исполнение резерва реализовано в [MD-05.2](REFRESH_EXECUTOR.md) с отдельной проверкой доступа.

Для `daily` нужен отдельный mapping/политика с `semantics=close`; это не объявляет CLOSE подтверждённым концом дня. Для MOEX bonds единица `percent_of_face`, валюта цены — пустая строка; валюты НКД/номинала проверяет существующий адаптер отдельно. Для shares — `currency_per_security` и подтверждённая валюта цены. `snapshot` включает LAST либо PREVPRICE с происхождением полей, не обещает свежую сделку.

Приоритет политики: конкретный листинг → его инструмент → тип инструмента, отдельно для каждого набора. Отключённое назначение не наследует default. Mapping для цены всегда привязан к листингу; политика по типу не создаёт внешних ID. Для metadata/payments допустим instrument, для FX — `scope=fx`, `target=BASE/QUOTE`, `unit=quote_per_base` и валюта QUOTE; эти наборы пока поддерживаются только тестовыми контрактами. Промежуточная конфигурация без mapping допустима, но `source-resolve` вернёт `mapping_missing` до выполнения задания.

MD-06 реализует протокол фиксации результата и offline выбор фактического наблюдения: [MARKET_RESULTS](MARKET_RESULTS.md). Сохранённый frozen plan используется writer даже после изменения конфигурации, а результат run воспроизводится по receipt v5. Исполнение/классификация причин резерва добавлены в MD-05.2; редактор остаётся MD-08.

## Проверки

```powershell
python tools/check.py
python tools/verify_source_routing.py --source data/md02-review/catalog.sqlite3 --directory data/new-md09-review
```

Вторая команда требует новый каталог и v2-источник, открытый только для чтения; копирует через SQLite backup API, мигрирует копию, сравнивает все прежние строки, проверяет повтор, integrity/FK и реальное восстановление v2. Не выводит приватные значения. В этой итерации проверено на `data/md09-review/`; повторять в новом каталоге. Backup рядом с копией не заменяет внешний backup владельца перед переключением рабочего хранения.
