"""Versioned, offline source configuration and request planning (MD-09 base).

Resolution neither downloads nor selects stored observations. The coordinator
freezes these plans; market_results validates and selects stored observations.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, UTC
import json

from capital_observatory.catalog import KINDS, CatalogError, currency, text_field
from capital_observatory.market_data import timestamp


DATASETS = {"latest", "daily", "metadata", "payments", "fx"}


class RoutingError(CatalogError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Capability:
    dataset: str
    scope: str
    kinds: tuple[str, ...]
    markets: tuple[str, ...]
    units: tuple[str, ...]
    semantics: tuple[str, ...]
    # Empty means any explicit canonical currency (or a currency-free unit).
    currencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdapterContract:
    code: str
    version: str
    transport: str
    delay: str
    capabilities: tuple[Capability, ...]


class AdapterRegistry:
    """Only explicitly registered, implemented contracts; no network discovery."""
    def __init__(self, contracts):
        self._contracts = {}
        for contract in contracts:
            if contract.code in self._contracts:
                raise RoutingError("adapter_duplicate", "Повтор адаптера")
            if not contract.capabilities:
                raise RoutingError("capability", "У адаптера нет реализованных наборов")
            self._contracts[contract.code] = contract

    def get(self, code):
        if code not in self._contracts:
            raise RoutingError("adapter_missing", "Адаптер источника не зарегистрирован")
        return self._contracts[code]

    def contracts(self):
        return tuple(self._contracts.values())


def default_registry():
    # Mirrors implemented MoexAdapter snapshot/history; no FX/payment promise.
    return AdapterRegistry((AdapterContract(
        "moex", "md04-v1", "http://iss.moex.com/iss/; redirects forbidden",
        "Задержка не подтверждена; LAST без даты остаётся incomplete",
        tuple(Capability(dataset, "listing", kinds, (market,), (unit,), (semantic,))
              for dataset, semantic in (("latest", "snapshot"), ("daily", "close"))
              for market, kinds, unit in (
                  ("shares", ("equity", "fund", "unknown"), "currency_per_security"),
                  ("bonds", ("bond", "unknown"), "percent_of_face"))),
    ),))


@dataclass(frozen=True)
class SourceMapping:
    source_id: str
    dataset: str
    scope: str
    target: str
    external_id: str
    venue: str = ""
    board: str = ""
    market: str = ""
    unit: str = ""
    currency: str = ""
    semantics: str = ""


@dataclass(frozen=True)
class SourcePolicy:
    scope: str
    target: str
    dataset: str
    sources: tuple[str, ...]
    enabled: bool = True
    fallback_on: str = "never"


@dataclass(frozen=True)
class SourceConfiguration:
    base_version: int
    mappings: tuple[SourceMapping, ...]
    policies: tuple[SourcePolicy, ...]


@dataclass(frozen=True)
class ConfigurationPreview:
    configuration: SourceConfiguration
    database_version: tuple[int, str]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class RouteRequest:
    scope: str
    target: str
    dataset: str
    unit: str
    currency: str
    semantics: str


@dataclass(frozen=True)
class PreparedSource:
    source_id: str
    adapter_code: str
    adapter_version: str
    mapping: SourceMapping
    access_status: str


@dataclass(frozen=True)
class RoutePlan:
    configuration_version: int
    request: RouteRequest
    policy_scope: str
    policy_target: str
    fallback_on: str
    candidates: tuple[PreparedSource, ...]
    warnings: tuple[str, ...]

    def select(self, failures=()):
        """Pure eligibility decision, not execution or an access authorization.

        Each failure is for the preceding candidate, in order. Only exhausted
        technical unavailability allows a reserve. 403, 429, mapping/schema,
        licensing and missing observations must never become this category.
        """
        if failures and (self.fallback_on != "temporary_unavailable"
                         or any(f != "temporary_unavailable" for f in failures)):
            raise RoutingError("fallback_forbidden", "Причина не разрешает резервный источник")
        if len(failures) >= len(self.candidates):
            raise RoutingError("source_unavailable", "Допустимые источники исчерпаны; сохранить прежние данные")
        return self.candidates[len(failures)]


def plan_from_dict(value):
    """Rehydrate the coordinator's immutable plan, without today's configuration."""
    return RoutePlan(
        value["configuration_version"], RouteRequest(**value["request"]),
        value["policy_scope"], value["policy_target"], value["fallback_on"],
        tuple(PreparedSource(**{**item, "mapping": SourceMapping(**item["mapping"])})
              for item in value["candidates"]), tuple(value["warnings"]))


def configuration_from_json(payload):
    """Strict, bounded file format; no URLs, credentials or arbitrary options."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise RoutingError("configuration", "Повтор ключа JSON")
            result[key] = value
        return result
    try:
        if len(payload) > 2_000_000:
            raise RoutingError("configuration", "Конфигурация слишком велика")
        data = json.loads(payload, object_pairs_hook=unique)
        if not isinstance(data, dict) or set(data) != {"base_version", "mappings", "policies"}:
            raise ValueError()
        if not isinstance(data["mappings"], list) or not isinstance(data["policies"], list):
            raise ValueError()
        policies = []
        for item in data["policies"]:
            if not isinstance(item["sources"], list):
                raise ValueError()
            policies.append(SourcePolicy(**{**item, "sources": tuple(item["sources"])}))
        return SourceConfiguration(data["base_version"],
                                   tuple(SourceMapping(**item) for item in data["mappings"]), tuple(policies))
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        if isinstance(exc, RoutingError):
            raise
        raise RoutingError("configuration", "Неверный формат конфигурации источников") from exc


class SourceRouter:
    def __init__(self, catalog, registry=None, *, clock=None):
        if catalog.schema_version < 3:
            raise RoutingError("migration_required", "Нужна явная миграция конфигурации до v3 с backup")
        self.catalog, self.db = catalog, catalog.db
        self.registry = registry if registry is not None else default_registry()
        self.clock = clock or (lambda: datetime.now(UTC))

    def _version(self):
        return self.db.execute("SELECT COALESCE(MAX(version),0) FROM source_config_revision").fetchone()[0]

    def configuration(self, version=None):
        with self.catalog.transaction(write=False):
            return self._configuration(version)

    def _configuration(self, version=None):
        version = self._version() if version is None else version
        if type(version) is not int or version < 0 or (version and not self.db.execute(
                "SELECT 1 FROM source_config_revision WHERE version=?", (version,)).fetchone()):
            raise RoutingError("version", "Версия конфигурации не найдена")
        mappings = tuple(SourceMapping(**{k: row[k] for k in SourceMapping.__dataclass_fields__})
                         for row in self.db.execute("SELECT * FROM source_mapping WHERE version=? ORDER BY source_id,dataset,scope,target", (version,)))
        policies = []
        for row in self.db.execute("SELECT * FROM source_policy WHERE version=? ORDER BY scope,target,dataset", (version,)):
            sources = tuple(r[0] for r in self.db.execute(
                "SELECT source_id FROM source_policy_member WHERE version=? AND scope=? AND target=? AND dataset=? ORDER BY priority",
                (version, row["scope"], row["target"], row["dataset"])))
            policies.append(SourcePolicy(row["scope"], row["target"], row["dataset"], sources,
                                         bool(row["enabled"]), row["fallback_on"]))
        return SourceConfiguration(version, mappings, tuple(policies))

    def _context(self, scope, target, dataset, *, policy=False):
        text_field(scope, "scope")
        text_field(dataset, "dataset")
        if dataset not in DATASETS:
            raise RoutingError("dataset", "Неизвестный набор данных")
        text_field(target, "target")
        if scope == "fx":
            parts = target.split("/")
            if (dataset != "fx" or len(parts) != 2 or parts[0] == parts[1]
                    or any(currency(p) != p for p in parts)):
                raise RoutingError("target", "Нужна явная пара BASE/QUOTE для FX")
            return None, None
        if dataset == "fx":
            raise RoutingError("target", "FX настраивается по паре валют")
        if scope == "kind" and policy:
            if target not in KINDS:
                raise RoutingError("target", "Неизвестный тип инструмента")
            return None, None
        if scope == "listing":
            listing = next((i for i in self.catalog.listings() if i.id == target), None)
            if listing is None:
                raise RoutingError("target", "Листинг не найден")
            instrument = next(i for i in self.catalog.instruments() if i.id == listing.instrument_id)
            return instrument, listing
        if scope == "instrument" and (policy or dataset in {"metadata", "payments"}):
            instrument = next((i for i in self.catalog.instruments() if i.id == target), None)
            if instrument is not None:
                return instrument, None
        raise RoutingError("target", "Для цен нужен конкретный листинг; неверная область/UUID")

    def _source(self, source_id):
        text_field(source_id, "source_id")
        row = self.db.execute("SELECT * FROM data_source WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise RoutingError("source_missing", "Источник не найден")
        if row["kind"] != "provider":
            raise RoutingError("source_kind", "Маршрутизация API требует provider")
        return row, self.registry.get(row["code"])

    def _mapping(self, mapping):
        instrument, listing = self._context(mapping.scope, mapping.target, mapping.dataset)
        source, adapter = self._source(mapping.source_id)
        text_field(mapping.external_id, "external_id", pattern=r"[A-Za-z0-9_.:/-]{1,160}")
        for key in ("venue", "board", "market", "unit", "semantics"):
            value = getattr(mapping, key)
            if value:
                text_field(value, key, pattern=r"[A-Za-z0-9_.:-]{1,100}")
            elif not isinstance(value, str):
                raise RoutingError("mapping", "Ожидается строка")
        if mapping.currency != "" and currency(mapping.currency) != mapping.currency:
            raise RoutingError("currency", "Нужен канонический код валюты")
        if mapping.currency is None:
            raise RoutingError("currency", "Для безвалютной единицы используется пустая строка")
        if listing:
            if (mapping.venue, mapping.board) != (listing.venue, listing.board) or not mapping.market:
                raise RoutingError("mapping", "Площадка/режим не совпадают или рынок неизвестен")
            if mapping.unit == "currency_per_security":
                if not mapping.currency or (listing.settlement_currency and mapping.currency != listing.settlement_currency):
                    raise RoutingError("currency", "Валюта цены не соответствует листингу")
            if mapping.unit == "percent_of_face" and mapping.currency:
                raise RoutingError("currency", "Процент номинала не является денежной ценой")
        elif any((mapping.venue, mapping.board, mapping.market)):
            raise RoutingError("mapping", "Биржевой контекст допустим только у листинга")
        if mapping.scope == "fx" and (mapping.currency != mapping.target.split("/")[1]
                                      or mapping.unit != "quote_per_base"):
            raise RoutingError("currency", "FX задаётся за одну единицу BASE в QUOTE")
        kind = instrument.kind if instrument else "currency"
        if not any(mapping.dataset == c.dataset and mapping.scope == c.scope and kind in c.kinds
                   and mapping.market in c.markets and mapping.unit in c.units and mapping.semantics in c.semantics
                   and (not c.currencies or mapping.currency in c.currencies)
                   for c in adapter.capabilities):
            raise RoutingError("capability", "Набор/тип/рынок/единица/семантика не поддерживаются адаптером")
        if adapter.code == "moex":
            if mapping.venue != "MOEX" or mapping.external_id != listing.symbol:
                raise RoutingError("mapping", "MOEX требует точные SECID и BOARDID своего листинга")
        return PreparedSource(source["id"], adapter.code, adapter.version, mapping, source["access_status"])

    def _validate(self, config):
        if not isinstance(config.mappings, tuple) or not isinstance(config.policies, tuple):
            raise RoutingError("configuration", "Нужны неизменяемые списки mappings/policies")
        if type(config.base_version) is not int or config.base_version < 0:
            raise RoutingError("version", "Нужна неотрицательная целая base_version")
        mapping_keys, identities, policy_keys, warnings = set(), set(), set(), set()
        for mapping in config.mappings:
            candidate = self._mapping(mapping)
            key = (mapping.source_id, mapping.dataset, mapping.scope, mapping.target)
            identity = (mapping.source_id, mapping.dataset, mapping.external_id, mapping.venue, mapping.board, mapping.market)
            if key in mapping_keys or identity in identities:
                raise RoutingError("mapping_duplicate", "Повтор или неоднозначность внешнего ID")
            mapping_keys.add(key)
            identities.add(identity)
            if candidate.access_status != "local_only":
                warnings.add(f"{candidate.adapter_code}: доступ {candidate.access_status}; план не разрешает сетевой запуск")
        for policy in config.policies:
            self._context(policy.scope, policy.target, policy.dataset, policy=True)
            key = (policy.scope, policy.target, policy.dataset)
            if key in policy_keys:
                raise RoutingError("policy_duplicate", "Повтор назначения")
            policy_keys.add(key)
            if type(policy.enabled) is not bool or not isinstance(policy.fallback_on, str) or policy.fallback_on not in {"never", "temporary_unavailable"}:
                raise RoutingError("policy", "Неверные enabled/fallback_on")
            if (not isinstance(policy.sources, tuple) or not policy.sources
                    or not all(isinstance(s, str) for s in policy.sources)
                    or len(set(policy.sources)) != len(policy.sources)):
                raise RoutingError("policy", "Нужен основной источник и уникальный упорядоченный резерв")
            for source_id in policy.sources:
                _, adapter = self._source(source_id)
                if not any(c.dataset == policy.dataset for c in adapter.capabilities):
                    raise RoutingError("capability", "Назначен неподдерживаемый набор")
            # Defaults may cover future instruments; missing mappings are diagnosed
            # per concrete target by resolve, never guessed from ticker.
        return tuple(sorted(warnings))

    def preview(self, configuration):
        with self.catalog.transaction(write=False):
            if configuration.base_version != self._version():
                raise RoutingError("stale_configuration", "base_version устарела")
            warnings = self._validate(configuration)
            return ConfigurationPreview(configuration, self.catalog._database_version(), warnings)

    def apply(self, preview):
        # Validate inside the write transaction too: previews are not authority.
        backup = self.catalog.backup()
        with self.catalog.transaction():
            if (preview.database_version != self.catalog._database_version()
                    or preview.configuration.base_version != self._version()):
                raise RoutingError("stale_configuration", "БД изменилась; повторите preview")
            self._validate(preview.configuration)
            config, version = preview.configuration, self._version() + 1
            self.db.execute("INSERT INTO source_config_revision VALUES (?,?)", (version, timestamp(self.clock(), optional=False)))
            for mapping in config.mappings:
                self.db.execute("INSERT INTO source_mapping VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                (version, *asdict(mapping).values()))
            for policy in config.policies:
                key = (version, policy.scope, policy.target, policy.dataset)
                self.db.execute("INSERT INTO source_policy VALUES (?,?,?,?,?,?)", (*key, int(policy.enabled), policy.fallback_on))
                for priority, source_id in enumerate(policy.sources):
                    self.db.execute("INSERT INTO source_policy_member VALUES (?,?,?,?,?,?)", (*key, priority, source_id))
        return version, backup

    def resolve(self, request, *, version=None):
        with self.catalog.transaction(write=False):
            config = self._configuration(version)
            return self._resolve(request, config)

    def _resolve(self, request, config):
        instrument, listing = self._context(request.scope, request.target, request.dataset)
        keys = [(request.scope, request.target)]
        if listing:
            keys.append(("instrument", instrument.id))
        if instrument:
            keys.append(("kind", instrument.kind))
        policy = next((p for key in keys for p in config.policies
                       if (p.scope, p.target) == key and p.dataset == request.dataset), None)
        if policy is None:
            raise RoutingError("unassigned", "Источник не назначен; произвольного выбора нет")
        if not policy.enabled:
            raise RoutingError("disabled", "Назначение отключено; наследование заблокировано")
        candidates, warnings = [], []
        for source_id in policy.sources:
            mapping = next((m for m in config.mappings if (m.source_id, m.scope, m.target, m.dataset)
                            == (source_id, request.scope, request.target, request.dataset)), None)
            if mapping is None:
                raise RoutingError("mapping_missing", "Нет явного внешнего ID для источника/набора/цели")
            candidate = self._mapping(mapping)
            if candidate.access_status == "disabled":
                raise RoutingError("access_disabled", "Источник отключён; резерв не обходит ограничение")
            if (mapping.unit, mapping.currency, mapping.semantics) != (request.unit, request.currency, request.semantics):
                raise RoutingError("incompatible", "Единица/валюта/смысл данных не совпадают с запросом")
            candidates.append(candidate)
            warnings.append(f"{candidate.adapter_code}: {candidate.access_status}; только offline план")
        return RoutePlan(config.base_version, request, policy.scope, policy.target,
                         policy.fallback_on, tuple(candidates), tuple(warnings))
