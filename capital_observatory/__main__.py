"""Run the desktop catalogue or its offline command line interface."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys

from capital_observatory.catalog import Catalog, CatalogError


DEFAULT_DB = Path(__file__).resolve().parents[1] / "data/catalog.sqlite3"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capital Observatory · общий каталог инструментов (offline)")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("init", help="Создать только схему справочника")
    commands.add_parser("list", help="Прочитать справочник из БД")
    for command in ("preview", "import"):
        sub = commands.add_parser(command)
        sub.add_argument("source", type=Path)
        sub.add_argument("--scope", default="portfolio-moex")
        if command == "import":
            sub.add_argument("--apply", action="store_true", required=True,
                             help="Записать справочник после вывода preview; сохранить backup БД")
    options = parser.parse_args(argv)
    try:
        with Catalog(options.db, create=options.command in (None, "init")) as catalog:
            if options.command is None:
                from capital_observatory.ui import run
                return run(catalog)
            if options.command == "init":
                print("Схема каталога v1 создана; данные отсутствуют")
            elif options.command == "list":
                print(json.dumps({"instruments": [asdict(i) for i in catalog.instruments()],
                                  "listings": [asdict(i) for i in catalog.listings()]},
                                 ensure_ascii=False, indent=2, default=str))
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
