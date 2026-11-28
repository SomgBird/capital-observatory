"""Run the desktop catalogue or its offline command line interface."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys

from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.legacy_market import preview_legacy_market, apply_legacy_market
from capital_observatory.market_data import MarketStore


DEFAULT_DB = Path(__file__).resolve().parents[1] / "data/catalog.sqlite3"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capital Observatory · общий каталог инструментов (offline)")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("init", help="Создать только схему справочника")
    commands.add_parser("list", help="Прочитать справочник из БД")
    commands.add_parser("market", help="Прочитать latest/daily/FX и источники из БД")
    migration = commands.add_parser("migrate", help="Обновить v1→v2 с резервной копией")
    migration.add_argument("--apply", action="store_true", required=True)
    for command in ("preview", "import", "market-preview", "market-import"):
        sub = commands.add_parser(command)
        sub.add_argument("source", type=Path)
        sub.add_argument("--scope", default="portfolio-moex")
        if command in ("import", "market-import"):
            sub.add_argument("--apply", action="store_true", required=True,
                             help="Записать справочник после вывода preview; сохранить backup БД")
    options = parser.parse_args(argv)
    try:
        with Catalog(options.db, create=options.command in (None, "init")) as catalog:
            if options.command is None:
                from capital_observatory.ui import run
                return run(catalog)
            if options.command == "init":
                print(f"Схема v{catalog.schema_version} готова; существующие данные сохранены")
            elif options.command == "migrate":
                backup = catalog.migrate()
                print(f"Схема v{catalog.schema_version}; " + (f"резервная копия: {backup}" if backup else "миграция уже применена"))
            elif options.command == "list":
                print(json.dumps({"instruments": [asdict(i) for i in catalog.instruments()],
                                  "listings": [asdict(i) for i in catalog.listings()]},
                                 ensure_ascii=False, indent=2, default=str))
            elif options.command == "market":
                store = MarketStore(catalog)
                print(json.dumps({"sources": [asdict(item) for item in store.sources()],
                                  "latest": [asdict(item) for item in store.latest()],
                                  "daily": [asdict(item) for item in store.daily()],
                                  "fx": [asdict(item) for item in store.fx_rates()],
                                  "local_imports": store.imports(),
                                  "last_sync_success_at": None}, ensure_ascii=False, indent=2, default=str))
            elif options.command in ("market-preview", "market-import"):
                preview = preview_legacy_market(catalog, options.source, scope=options.scope)
                print(json.dumps(asdict(preview), ensure_ascii=False, indent=2, default=str))
                if options.command == "market-import":
                    backup, changed = apply_legacy_market(catalog, preview)
                    print(f"Локальный кэш перенесён: {changed} полей/курсов; backup: {backup}. Синхронизация не выполнялась.")
            else:
                preview = catalog.preview_legacy(options.source, scope=options.scope)
                print(json.dumps({"namespace": preview.namespace,
                                  "rows": [asdict(row) for row in preview.rows]},
                                 ensure_ascii=False, indent=2, default=str))
                if preview.conflicts:
                    raise CatalogError("Импорт заблокирован конфликтами")
                if options.command == "import":
                    backup = catalog.apply_legacy(preview)
                    print(f"Справочник перенесён; резервная копия: {backup}")
    except (CatalogError, OSError, sqlite3.Error, ImportError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
