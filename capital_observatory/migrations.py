"""Additive schemas v2/v3: local observations and source routing, no coordinator."""

SCHEMA_VERSION = 3
QUOTE_FIELDS = ("price", "accrued_interest", "face_value", "yield_pct", "turnover", "lot_size")
QUOTE_COLUMNS = """
    source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
    listing_id TEXT NOT NULL REFERENCES trading_listing(id) ON DELETE RESTRICT,
    field TEXT NOT NULL CHECK(field IN ('price','accrued_interest','face_value','yield_pct','turnover','lot_size')),
    value TEXT CHECK(value IS NULL OR typeof(value)='text'),
    unit TEXT NOT NULL CHECK(unit IN ('currency_per_security','percent_of_face','percent_per_year',
        'currency_amount','securities_per_lot','unknown')),
    currency TEXT,
    observed_at TEXT, market_date TEXT, retrieved_at TEXT,
    quality TEXT NOT NULL CHECK(quality IN ('verified','legacy_unverified','incomplete')),
    missing_reason TEXT CHECK(value IS NOT NULL OR missing_reason IS NOT NULL),
    raw_market_time TEXT, recorded_at TEXT NOT NULL
"""
SCHEMA_V2 = (
    """CREATE TABLE schema_migration (
        version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)""",
    """CREATE TABLE data_source (
        id TEXT PRIMARY KEY NOT NULL, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('legacy','manual','provider')),
        access_status TEXT NOT NULL CHECK(access_status IN ('unverified','local_only','disabled'))
    )""",
    f"""CREATE TABLE market_quote_latest ({QUOTE_COLUMNS},
        PRIMARY KEY(source_id, listing_id, field))""",
    f"""CREATE TABLE market_quote_daily ({QUOTE_COLUMNS},
        session_date TEXT NOT NULL,
        finality TEXT NOT NULL CHECK(finality IN ('preliminary','confirmed')),
        revision INTEGER NOT NULL CHECK(revision>0), correction_reason TEXT,
        PRIMARY KEY(source_id, listing_id, session_date, field, revision))""",
    "CREATE INDEX daily_listing_date ON market_quote_daily(listing_id,session_date)",
    """CREATE TABLE fx_rate (
        source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
        base_currency TEXT NOT NULL, quote_currency TEXT NOT NULL,
        rate_date TEXT NOT NULL, rate TEXT NOT NULL CHECK(typeof(rate)='text'),
        retrieved_at TEXT, recorded_at TEXT NOT NULL,
        quality TEXT NOT NULL CHECK(quality IN ('verified','legacy_unverified')),
        revision INTEGER NOT NULL CHECK(revision>0), correction_reason TEXT,
        CHECK(base_currency <> quote_currency),
        PRIMARY KEY(source_id,base_currency,quote_currency,rate_date,revision))""",
    """CREATE TABLE market_import (
        id TEXT PRIMARY KEY NOT NULL,
        source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
        source_sha256 TEXT NOT NULL, imported_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status='imported'), warnings_json TEXT NOT NULL,
        UNIQUE(source_id,source_sha256))""",
    """CREATE TABLE market_quote_correction (
        id TEXT PRIMARY KEY NOT NULL,
        source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
        listing_id TEXT NOT NULL REFERENCES trading_listing(id) ON DELETE RESTRICT,
        field TEXT NOT NULL, previous_json TEXT NOT NULL, replacement_json TEXT NOT NULL,
        reason TEXT NOT NULL, recorded_at TEXT NOT NULL)""",
)

V1_COLUMNS = {
    "instrument": "id name kind isin face_currency status",
    "trading_listing": "id instrument_id venue board symbol trading_currency settlement_currency lot_size",
    "external_identifier": "namespace value instrument_id source_sha256",
}
V2_COLUMNS = {
    "schema_migration": "version name applied_at",
    "data_source": "id code name kind access_status",
    "market_quote_latest": "source_id listing_id field value unit currency observed_at market_date retrieved_at quality missing_reason raw_market_time recorded_at",
    "market_quote_daily": "source_id listing_id field value unit currency observed_at market_date retrieved_at quality missing_reason raw_market_time recorded_at session_date finality revision correction_reason",
    "fx_rate": "source_id base_currency quote_currency rate_date rate retrieved_at recorded_at quality revision correction_reason",
    "market_import": "id source_id source_sha256 imported_at status warnings_json",
    "market_quote_correction": "id source_id listing_id field previous_json replacement_json reason recorded_at",
}

# Whole configuration snapshots are append-only; every route keeps its revision.
SCHEMA_V3 = (
    """CREATE TABLE source_config_revision (
        version INTEGER PRIMARY KEY CHECK(version>0), recorded_at TEXT NOT NULL)""",
    """CREATE TABLE source_mapping (
        version INTEGER NOT NULL REFERENCES source_config_revision(version),
        source_id TEXT NOT NULL REFERENCES data_source(id),
        dataset TEXT NOT NULL CHECK(dataset IN ('latest','daily','metadata','payments','fx')),
        scope TEXT NOT NULL CHECK(scope IN ('listing','instrument','fx')),
        target TEXT NOT NULL, external_id TEXT NOT NULL,
        venue TEXT NOT NULL, board TEXT NOT NULL, market TEXT NOT NULL,
        unit TEXT NOT NULL, currency TEXT NOT NULL, semantics TEXT NOT NULL,
        PRIMARY KEY(version,source_id,dataset,scope,target),
        UNIQUE(version,source_id,dataset,external_id,venue,board,market))""",
    """CREATE TABLE source_policy (
        version INTEGER NOT NULL REFERENCES source_config_revision(version),
        scope TEXT NOT NULL CHECK(scope IN ('listing','instrument','kind','fx')),
        target TEXT NOT NULL,
        dataset TEXT NOT NULL CHECK(dataset IN ('latest','daily','metadata','payments','fx')),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        fallback_on TEXT NOT NULL CHECK(fallback_on IN ('never','temporary_unavailable')),
        PRIMARY KEY(version,scope,target,dataset))""",
    """CREATE TABLE source_policy_member (
        version INTEGER NOT NULL, scope TEXT NOT NULL, target TEXT NOT NULL, dataset TEXT NOT NULL,
        priority INTEGER NOT NULL CHECK(priority>=0),
        source_id TEXT NOT NULL REFERENCES data_source(id),
        PRIMARY KEY(version,scope,target,dataset,priority),
        UNIQUE(version,scope,target,dataset,source_id),
        FOREIGN KEY(version,scope,target,dataset)
            REFERENCES source_policy(version,scope,target,dataset))""",
)
V3_COLUMNS = {
    "source_config_revision": "version recorded_at",
    "source_mapping": "version source_id dataset scope target external_id venue board market unit currency semantics",
    "source_policy": "version scope target dataset enabled fallback_on",
    "source_policy_member": "version scope target dataset priority source_id",
}
