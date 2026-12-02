"""Run the desktop catalogue or its offline command line interface."""
import argparse
from dataclasses import asdict
from datetime import datetime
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
    migration = commands.add_parser("migrate", help="Обновить v1–v4→v5 с резервной копией")
    migration.add_argument("--apply", action="store_true", required=True)
    sync_status = commands.add_parser("sync-status", help="Прочитать сохранённое расписание, паузы и охват; без сети")
    sync_status.add_argument("--run", help="ID запуска для подробностей; без токена владения")
    commands.add_parser("sources", help="Прочитать конфигурацию и возможности источников без сети")
    add_source = commands.add_parser("source-add", help="Зарегистрировать реализованный API; доступ остаётся unverified")
    add_source.add_argument("code")
    add_source.add_argument("name")
    add_source.add_argument("--apply", action="store_true", required=True)
    for name in ("sources-preview", "sources-apply"):
        sub = commands.add_parser(name, help="Проверить полную конфигурацию источников; без сети")
        sub.add_argument("source", type=Path)
        if name == "sources-apply":
            sub.add_argument("--apply", action="store_true", required=True)
    route = commands.add_parser("source-resolve", help="Показать offline план выбора источника")
    route.add_argument("--scope", choices=("listing", "instrument", "fx"), required=True)
    route.add_argument("--target", required=True)
    route.add_argument("--dataset", choices=("latest", "daily", "metadata", "payments", "fx"), required=True)
    route.add_argument("--unit", required=True)
    route.add_argument("--currency", default="")
    route.add_argument("--semantics", required=True)
    route.add_argument("--version", type=int)
    resolved = commands.add_parser("market-resolve", help="Выбрать сохранённые наблюдения по политике; без сети")
    resolved.add_argument("--scope", choices=("listing", "fx"), required=True)
    resolved.add_argument("--target", required=True)
    resolved.add_argument("--dataset", choices=("latest", "daily", "fx"), required=True)
    resolved.add_argument("--unit", required=True)
    resolved.add_argument("--currency", default="")
    resolved.add_argument("--semantics", required=True)
    selection = resolved.add_mutually_exclusive_group()
    selection.add_argument("--version", type=int)
    selection.add_argument("--run", help="Точный результат прежнего запуска")
    moex = commands.add_parser("moex-preview", help="Проверить сохранённый JSON MOEX без сети и записи в БД")
    moex.add_argument("source", type=Path)
    moex.add_argument("--listing", required=True, help="UUID существующего листинга MOEX")
    moex.add_argument("--market", required=True, choices=("shares", "bonds"))
    moex.add_argument("--retrieved-at", required=True, type=datetime.fromisoformat,
                      help="Фактическое время получения ответа ISO 8601 со смещением UTC")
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
            elif options.command == "sync-status":
                from capital_observatory.sync import RefreshCoordinator
                coordinator = RefreshCoordinator(catalog)
                result = coordinator.run(options.run) if options.run else coordinator.status()
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            elif options.command == "market-resolve":
                from capital_observatory.market_results import MarketResults
                from capital_observatory.source_routing import RouteRequest
                result = MarketResults(catalog).read(RouteRequest(options.scope, options.target, options.dataset,
                    options.unit, options.currency, options.semantics), version=options.version, run_id=options.run)
                print(json.dumps(asdict(result), ensure_ascii=False, indent=2, default=str))
            elif options.command in {"sources", "source-add", "sources-preview", "sources-apply", "source-resolve"}:
                from capital_observatory.source_routing import SourceRouter, RouteRequest, configuration_from_json
                router = SourceRouter(catalog)
                if options.command == "sources":
                    result = {"configuration": asdict(router.configuration()),
                              "adapters": [asdict(a) for a in router.registry.contracts()],
                              "sources": [asdict(s) for s in MarketStore(catalog).sources()]}
                elif options.command == "source-add":
                    router.registry.get(options.code)
                    backup = catalog.backup()
                    result = {"source": asdict(MarketStore(catalog).add_source(
                        options.code, options.name, kind="provider", access_status="unverified")), "backup": backup}
                elif options.command == "source-resolve":
                    result = asdict(router.resolve(RouteRequest(options.scope, options.target, options.dataset,
                                    options.unit, options.currency, options.semantics), version=options.version))
                else:
                    with options.source.open("rb") as stream:
                        configuration = configuration_from_json(stream.read(2_000_001))
                    preview = router.preview(configuration)
                    result = asdict(preview)
                    if options.command == "sources-apply":
                        version, backup = router.apply(preview)
                        result.update({"saved_version": version, "backup": backup})
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            elif options.command == "market":
                store = MarketStore(catalog)
                print(json.dumps({"sources": [asdict(item) for item in store.sources()],
                                  "latest": [asdict(item) for item in store.latest()],
                                  "daily": [asdict(item) for item in store.daily()],
                                  "fx": [asdict(item) for item in store.fx_rates()],
                                  "local_imports": store.imports(),
                                  "last_sync_success_at": catalog.db.execute(
                                      "SELECT last_success_at FROM sync_state WHERE id=1").fetchone()[0]
                                  if catalog.schema_version >= 4 else None}, ensure_ascii=False, indent=2, default=str))
            elif options.command == "moex-preview":
                from capital_observatory.moex import MAX_BYTES, parse_snapshot
                listing = next((item for item in catalog.listings() if item.id == options.listing), None)
                if listing is None:
                    raise CatalogError("Листинг с таким UUID не найден")
                with options.source.open("rb") as stream:
                    snapshot = parse_snapshot(stream.read(MAX_BYTES + 1), listing, options.market,
                                              retrieved_at=options.retrieved_at)
                print(json.dumps(asdict(snapshot), ensure_ascii=False, indent=2, default=str))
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
