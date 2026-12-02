"""Desktop catalogue and CLI; only explicit refresh/startup can request data."""
import argparse
from dataclasses import asdict
from datetime import datetime, date, UTC
import json
from pathlib import Path
import sqlite3
import sys

from capital_observatory.catalog import Catalog, CatalogError
from capital_observatory.legacy_market import preview_legacy_market, apply_legacy_market
from capital_observatory.market_data import MarketStore


DEFAULT_DB = Path(__file__).resolve().parents[1] / "data/catalog.sqlite3"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capital Observatory · каталог и сохранённые рыночные данные")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command")
    legacy = commands.add_parser("legacy-preview", help="Проверить прежний JSON/XLSX без записи позиций и обращения к БД/сети")
    legacy.add_argument("source", type=Path)
    positions = commands.add_parser("positions", help="Read-only позиции и сценарий по локальной БД; без сети")
    positions.add_argument("source", type=Path)
    positions.add_argument("--mapping", type=Path, required=True,
                           help="JSON: bindings (ticker/listing_id/position_lot_size/source_id) и fx_sources")
    positions.add_argument("--budget", help="Явный бюджет сценария в RUB; не денежный остаток")
    positions.add_argument("--acknowledge-warnings", action="store_true")
    commands.add_parser("data-status", help="Состояние, охват и источники из БД; без сети")
    commands.add_parser("init", help="Создать только схему справочника")
    commands.add_parser("list", help="Прочитать справочник из БД")
    commands.add_parser("market", help="Прочитать latest/daily/FX и источники из БД")
    migration = commands.add_parser("migrate", help="Обновить v1–v7→v8 с резервной копией")
    migration.add_argument("--apply", action="store_true", required=True)
    for resource in ('portfolio', 'account'):
        commands.add_parser(resource + 's', help='Прочитать справочник без сети')
        for action in ('create', 'update', 'delete'):
            sub = commands.add_parser(f'{resource}-{action}', help='Изменить только метаданные; финансовые операции не создаются')
            if action != 'create':
                sub.add_argument('identity')
                sub.add_argument('--revision', type=int, required=True)
            if action != 'delete':
                sub.add_argument('source', type=Path, help='JSON с полями метаданных')
            sub.add_argument('--apply', action='store_true', required=True)
    for name in ('portfolio-link', 'portfolio-unlink'):
        sub = commands.add_parser(name, help='Связь N:M без распределения денег/бумаг')
        sub.add_argument('--portfolio', required=True)
        sub.add_argument('--account', required=True)
        sub.add_argument('--apply', action='store_true', required=True)
    context = commands.add_parser('portfolio-context', help='Метаданные выбранного контекста; без позиций/оценки')
    context.add_argument('--portfolio', help='Без ID — только реальные портфели и счета')
    sync_status = commands.add_parser("sync-status", help="Прочитать сохранённое расписание, паузы и охват; без сети")
    sync_status.add_argument("--run", help="ID запуска для подробностей; без токена владения")
    commands.add_parser("refresh", help="Ручное обновление сохранённого охвата с проверкой прав")
    commands.add_parser("history-status", help="Календарь и сохранённые диапазоны истории; без сети")
    for name in ("history-calendar-preview", "history-calendar-apply"):
        sub = commands.add_parser(name, help="Явный календарь торговых дат/публикации; без сети")
        sub.add_argument("source", type=Path)
        if name.endswith("apply"):
            sub.add_argument("--apply", action="store_true", required=True)
    backfill = commands.add_parser("history-backfill", help="Загрузить/продолжить выбранный диапазон: до 31 дня за команду")
    backfill.add_argument("--listing", required=True)
    backfill.add_argument("--from", dest="from_date", type=date.fromisoformat, required=True)
    backfill.add_argument("--till", dest="till_date", type=date.fromisoformat, required=True)
    backfill.add_argument("--unit", required=True)
    backfill.add_argument("--currency", default="")
    backfill.add_argument("--recheck", action="store_true", help="Повторно проверить начало диапазона, включая исправления")
    commands.add_parser("refresh-scope", help="Прочитать явный охват обновления; без сети")
    for name in ("refresh-scope-preview", "refresh-scope-apply"):
        sub = commands.add_parser(name, help="Полный охват: JSON base_version и requests; [] отключает обновление")
        sub.add_argument("source", type=Path)
        if name.endswith("apply"):
            sub.add_argument("--apply", action="store_true", required=True)
    commands.add_parser("source-access", help="Прочитать журнал подтверждений доступа; без сети")
    access = commands.add_parser("source-access-record", help="Явно подтвердить/отозвать права автоматического получения и локального хранения")
    access.add_argument("--source", required=True)
    access.add_argument("--dataset", required=True, choices=("latest", "daily", "metadata", "payments", "fx"))
    access.add_argument("--decision", required=True, choices=("grant", "revoke"))
    access.add_argument("--evidence", required=True, help="Основание/ссылка на применимые условия; HTTP 200 не подтверждает права")
    access.add_argument("--confirmed-by", required=True)
    access.add_argument("--expires-at", type=datetime.fromisoformat)
    access.add_argument("--apply", action="store_true", required=True)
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
        if options.command == "legacy-preview":
            from capital_observatory.legacy import storage
            from zipfile import BadZipFile
            from xml.etree.ElementTree import ParseError
            try:
                snapshot = (storage.import_book(options.source) if options.source.suffix.lower() == ".xlsx"
                            else storage.load(options.source))
            except (ValueError, ArithmeticError, BadZipFile, ParseError, KeyError) as exc:
                raise CatalogError(f"Некорректный legacy-файл: {exc}") from exc
            print(json.dumps({"mode": "read_only_transition", "groups": len(snapshot["groups"]),
                              "assets": len(snapshot["assets"]), "quotes": len(snapshot["quotes"]),
                              "planning_budget_present": "deposit" in snapshot,
                              "warnings": ["Позиции не проведены в журнал; счета, дата учёта и себестоимость не подтверждены.",
                                           "Котировки legacy не подтверждают единицы и рыночные даты; оценка не выполнялась.",
                                           "deposit — параметр плана, не денежный остаток."]}, ensure_ascii=False, indent=2))
            return 0
        with Catalog(options.db, create=options.command in (None, "init")) as catalog:
            if options.command in {'portfolios', 'accounts', 'portfolio-context', 'portfolio-link', 'portfolio-unlink',
                                   'portfolio-create', 'portfolio-update', 'portfolio-delete',
                                   'account-create', 'account-update', 'account-delete'}:
                from capital_observatory.portfolios import PortfolioDirectory
                directory = PortfolioDirectory(catalog)
                command = options.command
                if command in {'portfolios', 'accounts'}:
                    output = [asdict(item) for item in getattr(directory, command)()]
                elif command == 'portfolio-context':
                    output = asdict(directory.context(options.portfolio))
                elif command in {'portfolio-link', 'portfolio-unlink'}:
                    output = {'changed': getattr(directory, command.split('-')[1])(options.portfolio, options.account)}
                else:
                    entity, action = command.split('-')
                    if action == 'delete':
                        getattr(directory, 'delete_' + entity)(options.identity, options.revision)
                        output = {'deleted': options.identity}
                    else:
                        try:
                            values = json.loads(options.source.read_text(encoding='utf-8-sig'))
                            if not isinstance(values, dict):
                                raise ValueError('Ожидался JSON object с полями метаданных')
                            item = (getattr(directory, 'create_' + entity)(**values) if action == 'create' else
                                    getattr(directory, 'update_' + entity)(options.identity, options.revision, **values))
                        except (ValueError, TypeError, KeyError) as exc:
                            raise CatalogError(f'Метаданные не сохранены: {exc}') from exc
                        output = asdict(item)
                print(json.dumps(output, ensure_ascii=False, indent=2))
                return 0
            if options.command == "positions":
                from decimal import Decimal
                from capital_observatory.portfolio_view import PortfolioMarketService, PositionBinding, load_positions, plan_purchases
                from zipfile import BadZipFile
                from xml.etree.ElementTree import ParseError
                try:
                    config = json.loads(options.mapping.read_text(encoding="utf-8-sig"), parse_float=Decimal)
                    bindings = tuple(PositionBinding(row["ticker"], row["listing_id"],
                                     Decimal(str(row["position_lot_size"])), row.get("source_id"))
                                     for row in config["bindings"])
                    view = PortfolioMarketService(catalog).read(load_positions(options.source), bindings,
                                                                fx_sources=config.get("fx_sources"))
                    output = {"mode": "read_only_transition", "valuation": asdict(view)}
                    if options.budget is not None:
                        output["plan"] = asdict(plan_purchases(view, Decimal(options.budget),
                                                acknowledge_warnings=options.acknowledge_warnings))
                except (ValueError, ArithmeticError, TypeError, KeyError, BadZipFile, ParseError) as exc:
                    raise CatalogError(f"Позиции/сценарий недоступны: {exc}") from exc
                print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
                return 0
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
            elif options.command == "data-status":
                from capital_observatory.data_status import DataStatus
                print(json.dumps(DataStatus(catalog).read(), ensure_ascii=False, indent=2, default=str))
            elif options.command == "sync-status":
                from capital_observatory.sync import RefreshCoordinator
                coordinator = RefreshCoordinator(catalog)
                result = coordinator.run(options.run) if options.run else coordinator.status()
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            elif options.command == "refresh":
                from capital_observatory.refresh import RefreshExecutor
                result = RefreshExecutor(catalog).refresh()
                print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
                return 0 if result.status == "success" else 1
            elif options.command == "history-backfill":
                from capital_observatory.refresh import RefreshExecutor
                from capital_observatory.source_routing import RouteRequest
                from capital_observatory.history import HistorySettings
                request = RouteRequest("listing", options.listing, "daily", options.unit, options.currency, "close")
                result = RefreshExecutor(catalog).backfill(request, options.from_date, options.till_date,
                                                         recheck=options.recheck)
                ranges = HistorySettings(catalog, clock=lambda: datetime.now(UTC)).ranges()
                print(json.dumps({**asdict(result), "ranges": [r for r in ranges if r["run_id"] == result.run_id]},
                                 ensure_ascii=False, indent=2))
                return 0 if result.status == "success" else 1
            elif options.command in {"history-status", "history-calendar-preview", "history-calendar-apply"}:
                from capital_observatory.history import HistorySettings, calendar_from_json
                history = HistorySettings(catalog, clock=lambda: datetime.now(UTC))
                if options.command == "history-status":
                    result = {"calendar": history.configuration(), "ranges": history.ranges()}
                else:
                    with options.source.open("rb") as stream:
                        preview = history.preview(calendar_from_json(stream.read(2_000_001)))
                    result = asdict(preview)
                    if options.command.endswith("apply"):
                        version, backup = history.apply(preview)
                        result.update(saved_version=version, backup=backup)
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            elif options.command in {"refresh-scope", "refresh-scope-preview", "refresh-scope-apply",
                                     "source-access", "source-access-record"}:
                from capital_observatory.refresh import RefreshSettings, scope_from_json
                settings = RefreshSettings(catalog)
                if options.command == "refresh-scope":
                    version, requests = settings.scope()
                    result = {"base_version": version, "requests": [asdict(r) for r in requests]}
                elif options.command == "source-access":
                    result = settings.access_history()
                elif options.command == "source-access-record":
                    backup = catalog.backup()
                    result = {"access_revision": settings.record_access(options.source, options.dataset,
                        enabled=options.decision == "grant", evidence=options.evidence,
                        confirmed_by=options.confirmed_by, expires_at=options.expires_at), "backup": backup}
                else:
                    with options.source.open("rb") as stream:
                        version, requests = scope_from_json(stream.read(2_000_001))
                    preview = settings.preview_scope(requests, base_version=version)
                    result = asdict(preview)
                    if options.command == "refresh-scope-apply":
                        version, backup = settings.apply_scope(preview)
                        result.update(saved_version=version, backup=backup)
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
